from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable
import time
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from vibe.app_server._connection_protocol import CliAuthMechanism
from vibe.app_server._dispatch import RequestFailure, method_not_found
from vibe.app_server._model import ProtocolModel, validate_wire
from vibe.app_server.protocol import ClientInfo, ProtocolErrorCode
from vibe.core.telemetry.send import TelemetryClient
from vibe.setup.auth._auth_mechanism import AuthMechanism, has_configured_cli_oidc
from vibe.setup.auth._oidc_config import (
    OidcError,
    OidcFlowPreference,
    require_oidc_enabled,
)

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService


class OidcStartParams(ProtocolModel):
    flow: OidcFlowPreference | None = Field(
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
    ) -> None:
        self._service: OidcService | None = None
        self._telemetry_factory = telemetry_factory
        self._on_auth_mechanism_selected = on_auth_mechanism_selected
        self._on_credentials_changed = on_credentials_changed
        self._telemetry: TelemetryClient | None = None
        self._buffered_start: dict[str, Any] | None = None
        # Bounded buffer of failed/cancelled attempts that happened before any
        # OIDC session was stored on this handler; flushed if a retry succeeds.
        self._deferred_attempts: deque[tuple[tuple[str, dict[str, Any]], ...]] = deque(
            maxlen=_MAX_DEFERRED_ATTEMPTS
        )
        self._rebound_attempt_id: str | None = None
        self._rebound_mechanism: AuthMechanism | None = None

    async def cancel_in_flight(self) -> None:
        """Cancel any in-flight OIDC attempt (e.g. when the user explicitly
        switches to API-key setup on the same connection).
        """
        if self._service is not None:
            await self._service.cancel()
        self._rebound_attempt_id = None
        self._rebound_mechanism = None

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

    @staticmethod
    def _properties(attempt: OidcAttempt) -> dict[str, Any]:
        return {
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

    def _attempt_started(self, attempt: OidcAttempt) -> None:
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
            return
        events: list[tuple[str, dict[str, Any]]] = []
        if buffered is not None and buffered["attempt_id"] == attempt.attempt_id:
            events.append(("vibe.onboarding_sign_in.started", buffered))
        properties = self._properties(attempt) | {
            "status": status,
            "duration_ms": max(0, int((time.monotonic() - attempt.started_at) * 1000)),
        }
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

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo | None = None,
    ) -> ProtocolModel:
        try:
            allow_flag_off = method == "setup/oidc-clear" and has_configured_cli_oidc()
            if not allow_flag_off:
                require_oidc_enabled()
            service = self._ensure_service(allow_flag_off=allow_flag_off)
            match method:
                case "setup/oidc-start":
                    params = validate_wire(OidcStartParams, raw_params)
                    await self._configure_service_hooks(client_info)
                    attempt = (
                        await service.start()
                        if params.flow is None
                        else await service.start(flow=params.flow)
                    )
                    return OidcStartResponse(
                        attempt_id=attempt.attempt_id,
                        flow="device"
                        if getattr(attempt, "flow", None) == "device"
                        else None,
                    )
                case "setup/oidc-poll":
                    params = validate_wire(OidcAttemptParams, raw_params)
                    attempt = service.poll(params.attempt_id)
                    bound = (
                        self._rebind_for_attempt(attempt.attempt_id)
                        if attempt.status == "completed"
                        else None
                    )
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
                    )
                case "setup/oidc-cancel":
                    params = validate_wire(OidcAttemptParams, raw_params)
                    await service.cancel(params.attempt_id)
                    return ProtocolModel()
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
                "OIDC experiment failed; check flag/configuration, client registration, "
                "KeyRing availability, or explicitly re-login",
            ) from None
