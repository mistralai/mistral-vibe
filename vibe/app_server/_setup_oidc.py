from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
import os
import time
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from vibe.app_server._connection_protocol import CliAuthMechanism
from vibe.app_server._dispatch import RequestFailure, method_not_found
from vibe.app_server._model import ProtocolModel, validate_wire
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
    OidcFlowPreference,
    require_oidc_enabled,
)

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

type StoredApiKeyRemoval = Literal[
    "removed", "account_mismatch", "unverified", "failed", "skipped"
]


class OidcStartParams(ProtocolModel):
    flow: OidcFlowPreference | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    delegated: bool = Field(default=False, exclude_if=lambda value: not value)
    remove_stored_api_key: bool = Field(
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
    # Device authorization flow fields (RFC 8628); omitted for browser attempts.
    verification_uri: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    verification_uri_complete: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    user_code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    expires_in: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # The connection's bound CLI auth mechanism when this poll completed and
    # rebound a CLI connection; omitted otherwise.
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Outcome of local stored API key removal when migration cleanup was armed;
    # omitted otherwise (ADR 0014 compatible).
    stored_api_key_removal: StoredApiKeyRemoval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # True when OIDC sign-in persisted ignore_shell_api_key=True while an
    # explicit shell MISTRAL_API_KEY was set in the client's environment,
    # leaving it untouched for other tools; omitted when False.
    shell_api_key_preserved: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


class OidcCancelResponse(ProtocolModel):
    # Present only when the attempt had already completed and rebound a CLI
    # connection before cancellation arrived; omitted otherwise (serializes as {}).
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
        # Bounded buffer of failed/cancelled attempts that happened before any
        # OIDC session was stored on this handler; flushed if a retry succeeds.
        self._deferred_attempts: deque[tuple[tuple[str, dict[str, Any]], ...]] = deque(
            maxlen=_MAX_DEFERRED_ATTEMPTS
        )
        self._rebound_attempt_id: str | None = None
        self._rebound_mechanism: AuthMechanism | None = None
        self._cleanup_api_key_attempt_id: str | None = None
        self._disarmed_migration_attempt_id: str | None = None
        self._expected_migration_customer_id: str | None = None
        self._migration_is_process_env: bool = False
        self._cleaned_up_attempt_id: str | None = None
        self._cleaned_up_removal_result: StoredApiKeyRemoval | None = None
        self._cleaned_up_shell_api_key_preserved: bool = False
        self._attempt_shell_api_key_attempt_id: str | None = None
        self._attempt_had_shell_api_key: bool = False
        self._attempt_shell_api_key_environ: Mapping[str, str] | None = None
        self._starting_migration_attempt: bool = False
        self._migration_attempt_ids: set[str] = set()

    async def cancel_in_flight(self) -> None:
        """Cancel any in-flight OIDC attempt (e.g. when the user explicitly
        switches to API-key setup on the same connection).
        """
        if self._service is not None:
            await self._service.cancel()
        self._rebound_attempt_id = None
        self._rebound_mechanism = None
        self._cleanup_api_key_attempt_id = None
        self._disarmed_migration_attempt_id = None
        self._expected_migration_customer_id = None
        self._migration_is_process_env = False
        self._attempt_shell_api_key_attempt_id = None
        self._attempt_had_shell_api_key = False
        self._attempt_shell_api_key_environ = None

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
            self._cleanup_api_key_attempt_id = None
            self._disarmed_migration_attempt_id = None
            self._expected_migration_customer_id = None
            self._migration_is_process_env = False
            self._attempt_shell_api_key_attempt_id = None
            self._attempt_had_shell_api_key = False
            self._attempt_shell_api_key_environ = None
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
            # Missing configuration or analytics must not prevent sign-in.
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
            # Sign-in is not a model call; omit call_type until it has a DS mapping.
            "metadata": {},
        }
        if attempt.attempt_id in self._migration_attempt_ids:
            properties["trigger"] = "migration"
        return properties

    def _attempt_started(self, attempt: OidcAttempt) -> None:
        if self._starting_migration_attempt:
            self._migration_attempt_ids.add(attempt.attempt_id)
        properties = self._properties(attempt)
        # Always buffer the start event until the OIDC attempt finishes so an
        # in-progress sign-in never fires telemetry using an ambient API key
        # before the OIDC session is stored, and so ``started`` is flushed
        # right before ``done`` under the OIDC credential.
        self._buffered_start = properties

    def _rebind_for_attempt(self, attempt_id: str) -> AuthMechanism | None:
        if self._on_auth_mechanism_selected is None:
            return None
        if self._rebound_attempt_id != attempt_id:
            self._rebound_attempt_id = attempt_id
            self._rebound_mechanism = self._on_auth_mechanism_selected(
                AuthMechanism.OIDC
            )
        return self._rebound_mechanism

    def _attempt_done(
        self, attempt: OidcAttempt, status: Literal["success", "error", "cancelled"]
    ) -> None:
        if status == "success":
            self._rebind_for_attempt(attempt.attempt_id)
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
        if current_auth is None or current_auth.auth_mechanism != "oidc":
            # Never emit OIDC onboarding events over an ambient API key (even
            # if auth_mechanism.json could not be persisted on a read-only home).
            # Defer non-success attempts so a subsequent retry flushes them once
            # an OIDC session is active, preserving the connection's prior
            # auth_mechanism/auth_mechanism_source (e.g. an API-key user trying OIDC).
            if status != "success":
                prior_auth: dict[str, Any] = {}
                if current_auth is not None:
                    prior_auth["auth_mechanism"] = current_auth.auth_mechanism
                    if current_auth.auth_mechanism_source is not None:
                        prior_auth["auth_mechanism_source"] = (
                            current_auth.auth_mechanism_source
                        )
                self._deferred_attempts.append(
                    tuple(
                        (event_name, prior_auth | event_properties)
                        for event_name, event_properties in events
                    )
                )
            return
        while self._deferred_attempts:
            for event_name, event_properties in self._deferred_attempts.popleft():
                self._telemetry.send_telemetry_event(event_name, event_properties)
        for event_name, event_properties in events:
            self._telemetry.send_telemetry_event(event_name, event_properties)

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
        # Keep Authlib and JOSE out of the unflagged startup/import path.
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

    async def _verify_migration_account_ownership(
        self, expected_customer_id: str | None
    ) -> Literal["match", "account_mismatch", "unverified"]:
        expected = (expected_customer_id or "").strip()
        if not expected or self._fetch_oidc_customer_id is None:
            logger.warning(
                "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
                "account ownership could not be verified"
            )
            return "unverified"
        try:
            actual_raw = await self._fetch_oidc_customer_id()
        except Exception as exc:
            logger.warning(
                "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
                "failed to verify OIDC account (%s)",
                type(exc).__name__,
            )
            return "unverified"
        actual = (actual_raw or "").strip()
        if not actual:
            logger.warning(
                "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
                "OIDC account-context returned no customer_id"
            )
            return "unverified"
        if actual != expected:
            logger.warning(
                "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
                "signed-in OIDC account does not match API key customer_id"
            )
            return "account_mismatch"
        return "match"

    @staticmethod
    def _stored_keys_match_process_env(
        env_var: str, *, environ: Mapping[str, str] | None = None
    ) -> bool:
        """Whether at least one local stored key exists and every present stored
        copy matches the active shell ``env_var`` value.

        Prevents a ``process_env`` migration from deleting an unrelated stored
        API key belonging to a different account or workspace.
        """
        import hmac

        from keyring.errors import KeyringError

        from vibe.utils.api_keys import env_file_value, environment_api_key
        from vibe.utils.keyring import probe_api_key_from_keyring

        shell_value = (
            (environ.get(env_var) or None)
            if environ is not None and environ is not os.environ
            else environment_api_key(env_var)
        )
        if not shell_value:
            return False
        env_val = env_file_value(env_var)
        try:
            keyring_val = probe_api_key_from_keyring(env_var)
        except KeyringError:
            return False
        present = [value for value in (env_val, keyring_val) if value is not None]
        if not present:
            return False
        shell_bytes = shell_value.encode("utf-8", "surrogateescape")
        return all(
            hmac.compare_digest(value.encode("utf-8", "surrogateescape"), shell_bytes)
            for value in present
        )

    def _shell_api_key_preserved(self, attempt_id: str) -> bool:
        if (
            self._attempt_shell_api_key_attempt_id != attempt_id
            or not self._attempt_had_shell_api_key
        ):
            return False
        record = read_persisted_auth_mechanism_with_source()
        return (
            record is not None
            and record.mechanism is AuthMechanism.OIDC
            and record.ignore_shell_api_key
        )

    async def _cleanup_migrated_api_key(
        self,
        *,
        bound: AuthMechanism | None,
        expected_customer_id: str | None,
        is_process_env: bool = False,
        had_shell_api_key: bool = False,
        client_environ: Mapping[str, str] | None = None,
    ) -> tuple[StoredApiKeyRemoval | None, bool]:
        """Remove the old local stored ``MISTRAL_API_KEY`` after OIDC migration.

        Only runs once OIDC tokens and ``auth_mechanism.json = oidc`` are
        persisted, this connection is bound to OIDC, and the signed-in OIDC
        account's ``customer_id`` matches the captured API key ``customer_id``.
        Account ownership is verified whenever ``expected_customer_id`` is known
        — even for ``process_env`` migrations with no matching stored copy — so
        signing into a different org/account surfaces ``"account_mismatch"``
        or ``"unverified"`` instead of a plain success notice.
        Never revokes the remote API key and never deletes an explicit shell
        environment variable. When migrating a ``process_env`` key with no
        matching local stored copy and matching ownership, skips local removal
        cleanly (returning ``None`` rather than ``"skipped"`` so ``"skipped"``
        stays reserved for attempted-but-unremovable local keys).
        """
        if bound is not AuthMechanism.OIDC:
            return None, False
        persisted = read_persisted_auth_mechanism_with_source()
        if persisted is None or persisted.mechanism is not AuthMechanism.OIDC:
            return "failed", False
        shell_preserved = persisted.ignore_shell_api_key and had_shell_api_key

        from keyring.errors import KeyringError

        from vibe.core.config._defaults import DEFAULT_MISTRAL_API_ENV_KEY
        from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
        from vibe.setup.auth.api_key_persistence import (
            has_unremovable_env_file_api_key,
            remove_stored_api_key,
        )
        from vibe.setup.auth.whoami import clear_all_cached_whoami, clear_cached_whoami

        env_var = DEFAULT_MISTRAL_API_ENV_KEY
        should_remove = (
            await asyncio.to_thread(
                self._stored_keys_match_process_env, env_var, environ=client_environ
            )
            if is_process_env
            else True
        )
        if should_remove or bool((expected_customer_id or "").strip()):
            ownership = await self._verify_migration_account_ownership(
                expected_customer_id
            )
            if ownership != "match":
                return ownership, shell_preserved

        old_principal: str | None = None
        try:
            old_principal = await asyncio.to_thread(
                ApiKeyPlatformCredentialProvider(
                    env_var, bypass_oidc=True
                ).cached_principal
            )
        except Exception as exc:
            logger.warning(
                "Could not resolve legacy %s principal after OIDC migration (%s)",
                env_var,
                type(exc).__name__,
            )
        removal: StoredApiKeyRemoval | None = None
        if should_remove:
            try:
                # Never writes the process environment: a key the shell exports
                # stays, and one loaded from .env at start stops resolving once
                # the file no longer holds it.
                removed = await asyncio.to_thread(remove_stored_api_key, env_var)
            except (KeyringError, OSError, ValueError) as exc:
                logger.warning(
                    "Could not remove legacy stored %s after OIDC migration (%s)",
                    env_var,
                    type(exc).__name__,
                )
                return "failed", shell_preserved
            env_file_still_has_key = await asyncio.to_thread(
                has_unremovable_env_file_api_key, env_var
            )
            removal = (
                "removed" if (removed and not env_file_still_has_key) else "skipped"
            )
        try:
            if old_principal is not None:
                await asyncio.to_thread(clear_cached_whoami, old_principal)
            else:
                await asyncio.to_thread(clear_all_cached_whoami)
        except Exception as exc:
            logger.warning(
                "Could not clear cached whoami after OIDC migration (%s)",
                type(exc).__name__,
            )
        if self._on_api_key_migrated is not None:
            try:
                self._on_api_key_migrated(old_principal)
            except Exception:
                pass
        return removal, shell_preserved

    async def _maybe_cleanup_migrated_api_key(
        self, attempt_id: str, *, bound: AuthMechanism | None
    ) -> tuple[StoredApiKeyRemoval | None, bool]:
        if self._cleaned_up_attempt_id == attempt_id:
            return (
                self._cleaned_up_removal_result,
                self._cleaned_up_shell_api_key_preserved,
            )
        if self._disarmed_migration_attempt_id == attempt_id:
            self._disarmed_migration_attempt_id = None
            result: StoredApiKeyRemoval | None = (
                "skipped" if bound is AuthMechanism.OIDC else None
            )
            shell_preserved = (
                bound is AuthMechanism.OIDC
                and self._shell_api_key_preserved(attempt_id)
            )
            self._cleaned_up_attempt_id = attempt_id
            self._cleaned_up_removal_result = result
            self._cleaned_up_shell_api_key_preserved = shell_preserved
            return result, shell_preserved
        if self._cleanup_api_key_attempt_id != attempt_id:
            return None, (
                bound is AuthMechanism.OIDC
                and self._shell_api_key_preserved(attempt_id)
            )
        expected_customer_id = self._expected_migration_customer_id
        is_process_env = self._migration_is_process_env
        had_shell_api_key = (
            self._attempt_shell_api_key_attempt_id == attempt_id
            and self._attempt_had_shell_api_key
        )
        client_environ = (
            self._attempt_shell_api_key_environ
            if self._attempt_shell_api_key_attempt_id == attempt_id
            else None
        )
        self._cleanup_api_key_attempt_id = None
        self._expected_migration_customer_id = None
        self._migration_is_process_env = False
        result, shell_preserved = await self._cleanup_migrated_api_key(
            bound=bound,
            expected_customer_id=expected_customer_id,
            is_process_env=is_process_env,
            had_shell_api_key=had_shell_api_key,
            client_environ=client_environ,
        )
        self._cleaned_up_attempt_id = attempt_id
        self._cleaned_up_removal_result = result
        self._cleaned_up_shell_api_key_preserved = shell_preserved
        return result, shell_preserved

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

        params = validate_wire(OidcStartParams, raw_params)
        await self._configure_service_hooks(client_info)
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
        self._attempt_shell_api_key_attempt_id = attempt.attempt_id
        self._attempt_had_shell_api_key = had_shell_api_key
        self._attempt_shell_api_key_environ = client_environ
        if is_migration_request:
            self._migration_attempt_ids.add(attempt.attempt_id)
        if eligibility is not None and eligibility.eligible:
            self._cleanup_api_key_attempt_id = attempt.attempt_id
            self._disarmed_migration_attempt_id = None
            self._expected_migration_customer_id = eligibility.expected_customer_id
            self._migration_is_process_env = eligibility.is_process_env
        else:
            self._cleanup_api_key_attempt_id = None
            self._disarmed_migration_attempt_id = (
                attempt.attempt_id if is_migration_request else None
            )
            self._expected_migration_customer_id = None
            self._migration_is_process_env = False
        return OidcStartResponse(
            attempt_id=attempt.attempt_id,
            flow="device" if getattr(attempt, "flow", None) == "device" else None,
        )

    async def _handle_poll(
        self, service: OidcService, raw_params: dict[str, Any]
    ) -> OidcPollResponse:
        params = validate_wire(OidcAttemptParams, raw_params)
        attempt = service.poll(params.attempt_id)
        bound = (
            self._rebind_for_attempt(attempt.attempt_id)
            if attempt.status == "completed"
            else None
        )
        if attempt.status == "completed":
            removal, shell_preserved = await self._maybe_cleanup_migrated_api_key(
                attempt.attempt_id, bound=bound
            )
        else:
            removal, shell_preserved = None, False
        return OidcPollResponse(
            status=attempt.status,
            authorization_url=attempt.authorization_url,
            detail=attempt.detail,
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
        params = validate_wire(OidcAttemptParams, raw_params)
        already_completed = False
        try:
            already_completed = service.poll(params.attempt_id).status == "completed"
        except OidcError:
            pass
        await service.cancel(params.attempt_id)
        if already_completed or self._rebound_attempt_id == params.attempt_id:
            bound = self._rebind_for_attempt(params.attempt_id)
            removal, shell_preserved = await self._maybe_cleanup_migrated_api_key(
                params.attempt_id, bound=bound
            )
            return OidcCancelResponse(
                cli_auth_mechanism=bound,
                stored_api_key_removal=removal,
                shell_api_key_preserved=shell_preserved,
            )
        if self._cleanup_api_key_attempt_id == params.attempt_id:
            self._cleanup_api_key_attempt_id = None
            self._expected_migration_customer_id = None
            self._migration_is_process_env = False
        if self._disarmed_migration_attempt_id == params.attempt_id:
            self._disarmed_migration_attempt_id = None
        if self._attempt_shell_api_key_attempt_id == params.attempt_id:
            self._attempt_shell_api_key_attempt_id = None
            self._attempt_had_shell_api_key = False
            self._attempt_shell_api_key_environ = None
        return OidcCancelResponse()

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ProtocolModel:
        try:
            allow_flag_off = False
            if method == "setup/oidc-clear":
                allow_flag_off = has_configured_cli_oidc()
                if not allow_flag_off:
                    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

                    allow_flag_off = await asyncio.to_thread(
                        OidcCredentialStore().has_any_stored_session
                    )
            if not allow_flag_off:
                require_oidc_enabled()
            service = self._ensure_service(allow_flag_off=allow_flag_off)
            match method:
                case "setup/oidc-start":
                    return await self._handle_start(
                        service, raw_params, client_info, environ=environ
                    )
                case "setup/oidc-poll":
                    return await self._handle_poll(service, raw_params)
                case "setup/oidc-cancel":
                    return await self._handle_cancel(service, raw_params)
                case "setup/oidc-probe":
                    validate_wire(ProtocolModel, raw_params)
                    return OidcProbeResponse(**await service.probe())
                case "setup/oidc-clear":
                    validate_wire(ProtocolModel, raw_params)
                    await service.clear()
                    self._deferred_attempts.clear()
                    return ProtocolModel()
                case _:
                    raise method_not_found(method)
        except RequestFailure:
            raise
        except OidcError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from None
        except Exception:
            # Raw OAuth, validation and keyring errors may contain secrets.
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "CLI OIDC authentication failed; check configuration, client registration, "
                "KeyRing availability, or explicitly re-login",
            ) from None
