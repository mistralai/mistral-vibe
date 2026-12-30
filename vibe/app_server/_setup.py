"""Session-less ``setup/*`` methods for the pre-session host surface.

These serve a thin client's onboarding wizard exactly the way ``vibe/setup``
serves Python's in-process one: no session is opened, no trust gate fires,
and no runtime is built. Every write reuses the Python setup internals, so the
semantics stay identical to the in-process wizard.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import os
from typing import TYPE_CHECKING, Any, Literal, cast

from keyring.errors import KeyringError

from vibe import __version__
from vibe.app_server._credential_selection import (
    MISTRAL_API_KEY_ENV,
    AuthTelemetrySnapshot,
    _uses_extension_oidc,
    is_cli_connection,
    is_vscode_extension_connection,
)
from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server._provider_auth import active_credential_source, exports_same_key
from vibe.app_server._setup_oidc import OidcSignOutIncompleteFailure
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    SetupAuthStatusParams,
    SetupAuthStatusResponse,
    SetupLoadCredentialParams,
    SetupLogoutParams,
    SetupLogoutResponse,
    SetupProviderView,
    SetupSignOutParams,
    SetupStatusParams,
    SetupStatusResponse,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
    SetupSubmitChoicesParams,
    SetupSubmitChoicesResponse,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import (
    DEFAULT_ACTIVE_MODEL_CONFIG,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_PROVIDERS,
    ProviderConfig,
    VibeConfigSchema,
    build_default_orchestrator,
    load_dotenv_values,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.telemetry.types import LaunchContext
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    env_auth_mechanism_override,
    has_configured_cli_oidc,
)
from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    OidcFlow,
    oidc_enabled,
    resolve_oidc_flow,
    validate_oidc_url,
)
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
    load_api_key,
    persist_api_key,
    persist_provider_credentials,
    remove_api_key,
    resolve_api_key_provider,
)
from vibe.setup.auth.auth_state import (
    AuthState,
    AuthStateKind,
    _has_cli_oidc_provider_shape,
    _targets_default_cli_oidc_destination,
    assess_auth_state,
    supports_cli_oidc_provider,
)
from vibe.setup.auth.onboarding_context import (
    configured_active_provider_or_reason,
    pinned_console_api_base,
    provider_on_console,
    resolve_active_provider,
    with_console_sign_in_urls,
)
from vibe.utils.api_keys import has_provider_credential
from vibe.utils.session_environment import session_variables

if TYPE_CHECKING:
    from vibe.app_server._connection_protocol import ClientInfo

# Only written by the wizard path.
_THEME_FIELD = "/theme"
_API_KEY_AUTH_STATES = frozenset({
    AuthStateKind.OS_KEYRING,
    AuthStateKind.VIBE_HOME_ENV_FILE,
    AuthStateKind.PROCESS_ENV,
})


@dataclass(frozen=True, slots=True)
class SetupAuthContext:
    """One connection's environment and auth actions for setup RPCs."""

    environment: Mapping[str, str] | None
    on_auth_telemetry: Callable[[str, str], Awaitable[AuthTelemetrySnapshot | None]]
    on_oidc_sign_out: Callable[[str], Awaitable[bool | None]]
    on_oidc_sign_out_complete: Callable[[AuthMechanism | None], None]
    on_api_key_sign_out_complete: Callable[[], None] | None = None


class SetupRequestHandler:
    """The pre-session wizard surface: seed snapshot, key store, choice submit."""

    def __init__(
        self,
        harness_files: HarnessFilesManager,
        session_orchestrator: Callable[
            [str | None], Awaitable[ConfigOrchestrator[VibeConfigSchema]]
        ],
    ) -> None:
        self._harness_files = harness_files
        # What the process environment held before any dotenv load decides
        # whether a present key is the process's own (sign-out hides it) or
        # one Vibe stored (sign-out removes it). Captured once, like the CLI
        # controller captures it at construction.
        self._initial_environment = dict(os.environ)
        # The config a session in a given directory (None: the host's) sees,
        # cached layers included.
        self._session_orchestrator = session_orchestrator

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo,
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
        clear_oidc: Callable[[], Awaitable[bool]] | None = None,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> ProtocolModel:
        match method:
            case "setup/auth-status":
                validate_params(SetupAuthStatusParams, raw_params)
                response = await self._auth_status(
                    client_info,
                    desktop_credentials=desktop_credentials,
                    auth_context=auth_context,
                )
            case "setup/sign-out":
                validate_params(SetupSignOutParams, raw_params)
                response = await self._sign_out(
                    client_info,
                    desktop_credentials=desktop_credentials,
                    auth_context=auth_context,
                )
            case "setup/logout":
                validate_params(SetupLogoutParams, raw_params)
                response = await self._logout(
                    client_info,
                    desktop_credentials=desktop_credentials,
                    clear_oidc=clear_oidc,
                )
            case "setup/status":
                params = validate_params(SetupStatusParams, raw_params)
                response = await self._status(
                    params,
                    client_info,
                    desktop_credentials=desktop_credentials,
                    auth_context=auth_context,
                )
            case "setup/store-credential":
                params = validate_params(SetupStoreCredentialParams, raw_params)
                response = await self._store_credential(
                    params,
                    client_info,
                    on_auth_mechanism_selected=on_auth_mechanism_selected,
                    desktop_credentials=desktop_credentials,
                )
            case "setup/load-credential":
                params = validate_params(SetupLoadCredentialParams, raw_params)
                response = await self._load_credential(params)
            case "setup/submit-choices":
                params = validate_params(SetupSubmitChoicesParams, raw_params)
                response = await self._submit_choices(params)
            case _:
                raise method_not_found(method)
        return response

    async def _logout(
        self,
        client_info: ClientInfo,
        *,
        desktop_credentials: bool = False,
        clear_oidc: Callable[[], Awaitable[bool]] | None = None,
    ) -> SetupLogoutResponse:
        if client_info.entrypoint == "desktop" or desktop_credentials:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_REQUEST,
                "CLI sign-out is not available for Desktop connections",
            )
        from vibe.setup.auth.sign_out import CliSignOutError, sign_out_cli

        active_provider: ProviderConfig | None = None
        try:
            config = (await self._orchestrator()).config
            active_provider = configured_active_provider_or_reason(config)[0]
        except Exception:
            # A broken config must not prevent the user from clearing credentials.
            active_provider = None
        try:
            result = await sign_out_cli(
                active_provider=active_provider, clear_oidc=clear_oidc
            )
        except CliSignOutError as exc:
            raise RequestFailure(ProtocolErrorCode.INTERNAL_ERROR, str(exc)) from None
        return SetupLogoutResponse(
            signed_out=result.signed_out,
            cleared_oidc=result.cleared_oidc,
            cleared_api_key=result.cleared_api_key,
            env_var_still_set=result.env_var_still_set,
        )

    async def _orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]:
        # The same source Python's run_cli seeds the wizard from: the fully
        # resolved schema of the default orchestrator, never raw TOML.
        return await build_default_orchestrator(harness_files=self._harness_files)

    async def resolved_config(self) -> VibeConfigSchema:
        """The resolved user configuration for pre-session setup checks."""
        return (await self._orchestrator()).config

    def _assessment_environment(
        self, auth_context: SetupAuthContext | None
    ) -> tuple[Mapping[str, str], Mapping[str, str] | None]:
        """The pre-dotenv snapshot and private mapping for this connection."""
        if auth_context is None or auth_context.environment is None:
            return self._initial_environment, None
        return auth_context.environment, auth_context.environment

    async def _status(
        self,
        params: SetupStatusParams,
        client_info: ClientInfo,
        *,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> SetupStatusResponse:
        config = (await self._orchestrator()).config
        # The failed session's handshake names the provider (the runtime's
        # own resolution path), so the wizard seeds for the provider that
        # actually lacks a key — never the active provider, which can differ.
        configured = (
            configured_active_provider_or_reason(config)[0]
            if params.provider is None
            else _named_provider(config, params.provider)
        )
        provider = with_console_sign_in_urls(configured, config.console_base_url)
        offered, offered_urls_derived = _offered_mistral_provider(config, provider)
        pinned_console_url = _pinned_console_url()
        is_cli = is_cli_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        is_extension = is_vscode_extension_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        oidc_flag = oidc_enabled()
        (
            allow_provider_api_key,
            allow_offered_api_key,
            has_api_key,
            oidc_target_allowed,
        ) = await asyncio.to_thread(
            _resolve_setup_status_credentials,
            is_cli=is_cli,
            is_extension=is_extension,
            flag_enabled=oidc_flag,
            provider=provider,
            offered=offered,
            pinned_console_url=pinned_console_url,
        )
        # Transitional 1.30.x VS Code extension connections send
        # entrypoint="desktop" + VIBE_EXTENSION_KEY_FALLBACK without host
        # credentials; gate on is_extension so host-authenticated Desktop
        # connections never inherit oidc_enabled from an ambient env var.
        oidc_active = oidc_flag and (
            (
                client_info.entrypoint != "desktop"
                and not desktop_credentials
                and oidc_target_allowed
            )
            or (is_extension and _uses_extension_oidc(MISTRAL_API_KEY_ENV))
        )
        allow_api_key_setup = (
            allow_offered_api_key
            if allow_offered_api_key is not None
            else allow_provider_api_key
        )
        return SetupStatusResponse(
            provider=_provider_view(
                provider,
                allow_mistral_api_key_setup=(
                    allow_provider_api_key if oidc_flag else None
                ),
            ),
            console_base_url=config.console_base_url,
            vibe_base_url=config.vibe_base_url,
            active_model=_active_model(config),
            theme=config.theme,
            supports_browser_sign_in=provider.supports_browser_sign_in,
            # An empty env var names no secret to resolve, exactly as
            # require_active_provider_api_key skips such providers.
            has_api_key=has_api_key,
            enable_system_trust_store=config.enable_system_trust_store,
            pinned_console_url=pinned_console_url,
            sign_in_urls_derived=provider != configured,
            mistral_provider=(
                _provider_view(
                    offered,
                    allow_mistral_api_key_setup=(
                        allow_offered_api_key if oidc_flag else None
                    ),
                )
                if offered is not None
                else None
            ),
            mistral_sign_in_urls_derived=offered_urls_derived,
            oidc_enabled=oidc_active,
            oidc_flow=_resolved_oidc_flow(flag_enabled=oidc_active),
            allow_mistral_api_key_setup=(allow_api_key_setup if oidc_flag else None),
            active_credential_source=await _setup_credential_source(
                provider,
                is_cli=is_cli,
                is_extension=is_extension,
                pinned_console_url=pinned_console_url,
                auth_context=auth_context,
            ),
            mistral_active_credential_source=(
                await _setup_credential_source(
                    offered,
                    is_cli=is_cli,
                    is_extension=is_extension,
                    pinned_console_url=pinned_console_url,
                    auth_context=auth_context,
                )
                if offered is not None
                else None
            ),
        )

    async def _auth_status(
        self,
        client_info: ClientInfo,
        *,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> SetupAuthStatusResponse:
        provider = _seed_provider((await self._orchestrator()).config)
        env_var = provider.api_key_env_var
        pinned_console_url = _pinned_console_url()
        uses_mistral_oidc = bool(env_var) and _provider_supports_connection_oidc(
            provider, pinned_console_url=pinned_console_url
        )
        auth = (
            await auth_context.on_auth_telemetry(env_var, provider.api_base)
            if uses_mistral_oidc and auth_context is not None
            else None
        )
        initial_environment, environ = self._assessment_environment(auth_context)
        response = _auth_status_response(
            provider,
            initial_environment=initial_environment,
            pinned_console_url=pinned_console_url,
            environ=environ,
        )
        is_extension = is_vscode_extension_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        if auth is not None and _is_cli_oidc(auth):
            # Project the credential this connection actually selected onto the
            # existing wire states; never authenticate through its fallback.
            presence = auth.selected_credential_presence
            if presence is None:
                raise _unknown_oidc_presence()
            if presence:
                sign_out_available = True
                if is_extension:
                    sign_out_available = (
                        response.sign_out_available
                        or response.auth_state == "signed_out"
                    )
            else:
                # A missing bound OIDC session is not authentication through
                # the fallback, but its removable fallback may still be cleaned.
                sign_out_available = response.sign_out_available
            return response.model_copy(
                update={
                    "authenticated": presence,
                    "auth_state": "os_keyring" if presence else "signed_out",
                    "auth_mechanism": "oidc" if presence else None,
                    "sign_out_available": sign_out_available,
                }
            )
        if (
            is_extension
            and uses_mistral_oidc
            and auth is not None
            and auth.oidc_presence_applicable
            and auth.oidc_credential_presence is None
        ):
            if auth.selected_credential_presence is None:
                raise _unknown_oidc_presence()
            # The API key is known, but sign-out must not leave an unread OIDC
            # session behind or remove the key before that session is cleared.
            return response.model_copy(update={"sign_out_available": False})
        return response

    async def _sign_out(
        self,
        client_info: ClientInfo,
        *,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> ProtocolModel:
        provider = _seed_provider((await self._orchestrator()).config)
        env_var = provider.api_key_env_var
        pinned_console_url = _pinned_console_url()
        uses_mistral_oidc = bool(env_var) and _provider_supports_connection_oidc(
            provider, pinned_console_url=pinned_console_url
        )
        auth = (
            await auth_context.on_auth_telemetry(env_var, provider.api_base)
            if uses_mistral_oidc and auth_context is not None
            else None
        )
        initial_environment, environ = self._assessment_environment(auth_context)
        state = _assess_provider(provider, initial_environment, environ=environ)
        is_extension = is_vscode_extension_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        invalid_oidc_clearable = uses_mistral_oidc and _can_clear_invalid_oidc_config(
            provider, pinned_console_url=pinned_console_url
        )
        oidc_selected = auth is not None and _is_cli_oidc(auth)
        if _has_unknown_oidc_presence(
            auth,
            uses_mistral=uses_mistral_oidc,
            invalid_oidc_clearable=invalid_oidc_clearable,
            is_extension=is_extension,
        ):
            raise _unknown_oidc_presence()
        known_oidc_present = uses_mistral_oidc and (
            (
                oidc_selected
                and auth is not None
                and auth.selected_credential_presence is True
            )
            or (
                is_extension
                and auth is not None
                and auth.oidc_credential_presence is True
            )
        )

        async def remove_fallback() -> None:
            try:
                await asyncio.to_thread(
                    remove_api_key, provider, ignore_keyring_errors_on_skip_flag=True
                )
            except (OSError, ValueError, KeyringError) as exc:
                raise RequestFailure(
                    ProtocolErrorCode.INTERNAL_ERROR, f"Failed to sign out: {exc}"
                ) from exc

        if env_var and (
            known_oidc_present
            or _should_retry_oidc_sign_out(
                auth,
                uses_mistral=uses_mistral_oidc,
                oidc_selected=oidc_selected,
                is_cli=is_cli_connection(
                    client_info, has_connection_credentials=desktop_credentials
                ),
                is_extension=is_extension,
                invalid_oidc_clearable=invalid_oidc_clearable,
            )
        ):
            if auth_context is None:
                raise RequestFailure(
                    ProtocolErrorCode.INTERNAL_ERROR,
                    "OIDC sign-out is unavailable on this connection",
                )
            if (
                is_extension
                and not state.sign_out_available
                and state.kind is not AuthStateKind.SIGNED_OUT
            ):
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    f"Sign out is not available for auth state: {state.kind.value}",
                )
            mechanism = (
                AuthMechanism.API_KEY
                if not is_extension and state.can_use_active_provider
                else None
            )
            # Always remove the inactive credential before the active one so a
            # storage failure leaves the active credential intact and sign-out
            # retryable:
            # - Active OIDC + fallback API key (extension): remove fallback key
            #   first, then clear active OIDC.
            # - Active API key + dormant/pending OIDC (extension or CLI rebound
            #   to API key): clear dormant/pending OIDC first, then remove
            #   active API key.
            if is_extension and oidc_selected and state.sign_out_available:
                await remove_fallback()
            try:
                cleared_oidc = await auth_context.on_oidc_sign_out(env_var)
            except OidcSignOutIncompleteFailure:
                auth_context.on_oidc_sign_out_complete(mechanism)
                raise
            if (
                not known_oidc_present
                and cleared_oidc is False
                and not state.sign_out_available
            ):
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    f"Sign out is not available for auth state: {state.kind.value}",
                )
            remove_api_key_after = state.sign_out_available and (
                not oidc_selected
                or (
                    not is_extension
                    and not known_oidc_present
                    and cleared_oidc is False
                )
            )
            try:
                if remove_api_key_after:
                    await remove_fallback()
                    if not is_extension:
                        mechanism = None
            finally:
                # Rebind and announce after any fallback/active key removal has
                # finished so subscribers observe the settled post-sign-out state.
                auth_context.on_oidc_sign_out_complete(mechanism)
            return ProtocolModel()
        if not state.sign_out_available:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"Sign out is not available for auth state: {state.kind.value}",
            )
        await remove_fallback()
        if (
            auth_context is not None
            and auth_context.on_api_key_sign_out_complete is not None
        ):
            auth_context.on_api_key_sign_out_complete()
        return ProtocolModel()

    async def _store_credential(
        self,
        params: SetupStoreCredentialParams,
        client_info: ClientInfo,
        *,
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
        desktop_credentials: bool = False,
    ) -> SetupStoreCredentialResponse:
        orchestrator = await self._credential_orchestrator(params)
        provider = _named_provider(orchestrator.config, params.provider)
        target_provider = resolve_api_key_provider(provider)
        is_cli = is_cli_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        is_extension = is_vscode_extension_connection(
            client_info, has_connection_credentials=desktop_credentials
        )
        can_select_auth_mechanism = is_cli or is_extension
        # CLI / ACP / VS Code connections always allow storing an explicit
        # Mistral API key as a fallback even while CLI OIDC is active
        # (persisting ``auth_mechanism.json = "api_key"`` and rebinding the
        # connection). Non-CLI/non-extension connections (including Desktop /
        # host-authenticated ones, which cannot read the shared CLI keyring
        # slot back or update CLI ``auth_mechanism.json``) remain gated for
        # default Mistral SaaS while CLI OIDC is active. Custom/on-prem
        # consoles and third-party providers remain unaffected.
        if (
            not can_select_auth_mechanism
            and target_provider.api_key_env_var == "MISTRAL_API_KEY"
            and not await asyncio.to_thread(
                _allow_mistral_api_key_store,
                is_cli=can_select_auth_mechanism,
                custom_domain=params.custom_domain,
                provider=with_console_sign_in_urls(
                    target_provider, orchestrator.config.console_base_url
                ),
                pinned_console_url=_pinned_console_url(),
                desktop=client_info.entrypoint == "desktop" or desktop_credentials,
            )
        ):
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, "OIDC mode requires browser sign-in."
            )
        # Blocking persistence runs inline (not in a thread): the telemetry it
        # emits needs the running loop. The orchestrator built above is reused
        # for that telemetry instead of paying a second config build.
        outcome = persist_api_key(
            target_provider,
            params.api_key,
            orchestrator=orchestrator,
            launch_context=_launch_context(client_info),
            custom_domain=params.custom_domain,
            persist_cli_auth_mechanism=can_select_auth_mechanism,
        )
        response = _store_response(outcome)
        if response.outcome == "completed" and exports_same_key(
            target_provider.api_key_env_var, params.api_key
        ):
            response = response.model_copy(update={"same_as_process_env": True})
        is_first_party_mistral_key = target_provider.backend == Backend.MISTRAL and (
            not target_provider.api_key_env_var
            or target_provider.api_key_env_var == "MISTRAL_API_KEY"
        )
        if (
            can_select_auth_mechanism
            and response.outcome == "completed"
            and is_first_party_mistral_key
            and on_auth_mechanism_selected is not None
        ):
            bound = on_auth_mechanism_selected(AuthMechanism.API_KEY)
            if bound is not None:
                response = response.model_copy(update={"cli_auth_mechanism": bound})
        return response

    async def _load_credential(
        self, params: SetupLoadCredentialParams
    ) -> SetupStoreCredentialResponse:
        orchestrator = await self._credential_orchestrator(params)
        provider = _named_provider(orchestrator.config, params.provider)
        return _store_response(
            load_api_key(resolve_api_key_provider(provider), params.api_key)
        )

    async def _credential_orchestrator(
        self, params: SetupStoreCredentialParams | SetupLoadCredentialParams
    ) -> ConfigOrchestrator[VibeConfigSchema]:
        """The config naming the provider: the wizard's, else the one a model
        picker lists models from, organization config included.
        """
        if params.cwd is None:
            wizard = await self._orchestrator()
            if _has_provider(wizard.config, params.provider):
                return wizard
        return await self._session_orchestrator(params.cwd)

    async def _submit_choices(
        self, params: SetupSubmitChoicesParams
    ) -> SetupSubmitChoicesResponse:
        config = (await self._orchestrator()).config
        provider, provider_drift = _merged_provider(config, params.provider)
        console_base_url = params.console_base_url
        pin = _pinned_console_url()
        if pin is not None:
            # The same pin-wins rule as ACP's `_resolve_sign_in_provider`: a
            # drifted client cannot persist another deployment.
            # A split-horizon API base configured for the pin is preserved.
            pinned_provider = provider_on_console(
                provider, pin, pinned_console_api_base(provider, pin)
            )
            provider_drift = provider_drift or pinned_provider != provider
            provider = pinned_provider
            console_base_url = _pinned_console_account_base(provider, pin)
        console_drift = (
            console_base_url is not None and console_base_url != config.console_base_url
        )
        vibe_drift = (
            params.vibe_base_url is not None
            and params.vibe_base_url != config.vibe_base_url
        )
        failures: list[str] = []
        if provider_drift or console_drift or vibe_drift:
            result = await persist_provider_credentials(
                ProviderCredentialsPersistRequest(
                    # The wizard always includes the provider; per-field drift
                    # is expressed by the URL fields below.
                    provider=provider,
                    console_base_url=console_base_url if console_drift else None,
                    vibe_base_url=params.vibe_base_url if vibe_drift else None,
                ),
                reason="onboarding",
            )
            failures = _persist_failures(result)
        if params.theme is not None:
            failures.extend(await self._apply_theme(params.theme))
        if failures:
            return SetupSubmitChoicesResponse(
                outcome="provider_config_error", failures=failures
            )
        return SetupSubmitChoicesResponse(outcome="completed")

    async def _apply_theme(self, theme: str) -> list[str]:
        orchestrator = await self._orchestrator()
        failures = await orchestrator.set_field(
            _THEME_FIELD, theme, reason="onboarding"
        )
        if not failures:
            return []
        for failure in failures:
            logger.error("Failed to persist theme to config", exc_info=failure)
        return ["theme"]


def _resolve_setup_status_credentials(
    *,
    is_cli: bool,
    is_extension: bool = False,
    flag_enabled: bool,
    provider: ProviderConfig,
    offered: ProviderConfig | None,
    pinned_console_url: str | None,
) -> tuple[bool, bool | None, bool, bool]:
    allow_provider = _allow_mistral_api_key_setup(
        is_cli=is_cli,
        is_extension=is_extension,
        flag_enabled=flag_enabled,
        provider=provider,
        pinned_console_url=pinned_console_url,
    )
    allow_offered = (
        _allow_mistral_api_key_setup(
            is_cli=is_cli,
            is_extension=is_extension,
            flag_enabled=flag_enabled,
            provider=offered,
            pinned_console_url=pinned_console_url,
        )
        if offered is not None
        else None
    )
    has_api_key = has_provider_credential(provider)
    oidc_target = offered if offered is not None else provider
    from vibe.setup.auth.auth_state import supports_cli_oidc_provider

    oidc_target_allowed = supports_cli_oidc_provider(oidc_target)
    return allow_provider, allow_offered, has_api_key, oidc_target_allowed


def _allow_mistral_api_key_setup(
    *,
    is_cli: bool = False,
    is_extension: bool | None = None,
    flag_enabled: bool | None = None,
    custom_domain: bool = False,
    provider: ProviderConfig | None = None,
    pinned_console_url: str | None = None,
) -> bool:
    """Whether ``setup/status`` offers Mistral API-key setup.

    CLI connections (``cli``, ``programmatic``, ``acp`` without host-provided
    connection credentials) always allow explicit API-key setup as a fallback
    even while CLI OIDC is active; storing a key persists
    ``auth_mechanism.json = "api_key"`` and rebinds the connection.

    Non-CLI connections (Desktop / host-authenticated clients, which cannot
    read the shared CLI keyring slot back) check the configured CLI mechanism
    rather than an ephemeral shell-key override so an exported
    ``MISTRAL_API_KEY`` cannot unlock writes into the CLI slot while CLI OIDC
    is active. Custom/on-prem consoles (explicit custom-domain sign-in,
    admin-pinned console URL, or a provider not targeting the default Mistral
    platform) keep API-key setup available.
    """
    if (
        is_cli
        or is_extension is True
        or custom_domain
        or pinned_console_url is not None
    ):
        return True
    if provider is not None:
        from vibe.setup.auth.auth_state import supports_cli_oidc_provider

        if not supports_cli_oidc_provider(provider):
            return True
    # The VS Code extension's app-server spawns with
    # ``VIBE_EXTENSION_KEY_FALLBACK`` and offers its own sign-in surfaces, so
    # status keeps offering API-key setup there when caller did not already
    # exclude extension connections (e.g. host-authenticated Desktop).
    if is_extension is None and _uses_extension_oidc(MISTRAL_API_KEY_ENV):
        return True
    enabled = oidc_enabled() if flag_enabled is None else flag_enabled
    return not (enabled and has_configured_cli_oidc())


def _allow_mistral_api_key_store(
    *,
    is_cli: bool = False,
    flag_enabled: bool | None = None,
    custom_domain: bool = False,
    provider: ProviderConfig | None = None,
    pinned_console_url: str | None = None,
    desktop: bool = False,
) -> bool:
    """Whether ``setup/store-credential`` accepts a Mistral API key.

    Same gate as ``setup/status``, except a plain (non-desktop,
    non-host-authenticated) connection without an exported shell
    ``MISTRAL_API_KEY`` may still store its own persisted key while the CLI
    is configured for OIDC — the extension stores its key through this path,
    and a successful write cancels any in-flight OIDC sign-in. An exported
    shell key must not unlock the write, and desktop/host-authenticated
    connections are rejected because they cannot read the shared CLI keyring
    slot back. CLI connections always allow the write as a fallback, like
    ``setup/status`` does.
    """
    if is_cli or custom_domain or pinned_console_url is not None:
        return True
    if provider is not None:
        from vibe.setup.auth.auth_state import supports_cli_oidc_provider

        if not supports_cli_oidc_provider(provider):
            return True
    enabled = oidc_enabled() if flag_enabled is None else flag_enabled
    if not enabled or not has_configured_cli_oidc():
        return True
    if os.environ.get("MISTRAL_API_KEY") or desktop:
        return False
    return True


def _resolved_oidc_flow(*, flag_enabled: bool) -> OidcFlow | None:
    """Server-resolved OIDC flow for onboarding copy; ``None`` when OIDC is
    disabled or ``VIBE_CLI_OIDC_FLOW`` is invalid (so ``setup/status`` never
    fails on a bad env override before sign-in starts).
    """
    if not flag_enabled:
        return None
    try:
        return resolve_oidc_flow()
    except OidcError:
        return None


def _seed_provider(config: VibeConfigSchema) -> ProviderConfig:
    """The wizard's provider: the canonical rule `OnboardingContext` uses."""
    return resolve_active_provider(config)


def _provider_view(
    provider: ProviderConfig, *, allow_mistral_api_key_setup: bool | None = None
) -> SetupProviderView:
    return SetupProviderView(
        name=provider.name,
        api_base=provider.api_base,
        api_key_env_var=provider.api_key_env_var,
        browser_auth_base_url=provider.browser_auth_base_url,
        browser_auth_api_base_url=provider.browser_auth_api_base_url,
        browser_auth_allow_origin_rewrite=provider.browser_auth_allow_origin_rewrite,
        allow_mistral_api_key_setup=allow_mistral_api_key_setup,
    )


def _offered_mistral_provider(
    config: VibeConfigSchema, seeded: ProviderConfig
) -> tuple[ProviderConfig | None, bool]:
    """The Mistral provider to offer next to a seeded one without browser
    sign-in, and whether its sign-in URLs come from console_base_url.
    """
    if seeded.supports_browser_sign_in:
        return None, False
    base = config.get_mistral_provider() or DEFAULT_PROVIDERS[0]
    mistral = with_console_sign_in_urls(base, config.console_base_url)
    if not mistral.supports_browser_sign_in:
        return None, False
    return mistral, mistral != base


def _active_model(config: VibeConfigSchema) -> str:
    try:
        return config.get_active_model().alias
    except ValueError:
        return DEFAULT_ACTIVE_MODEL_CONFIG.alias


def _has_provider(config: VibeConfigSchema, name: str) -> bool:
    return any(p.name == name for p in (*config.providers, *DEFAULT_PROVIDERS))


def _named_provider(config: VibeConfigSchema, name: str) -> ProviderConfig:
    for provider in (*config.providers, *DEFAULT_PROVIDERS):
        if provider.name == name:
            return provider
    raise RequestFailure(
        ProtocolErrorCode.INVALID_PARAMS, f"Unknown setup provider: {name}"
    )


def _pinned_console_url() -> str | None:
    # Lazy import: the onboarding context would push
    # `import vibe.app_server.stdio` over its startup import budget.
    from vibe.setup.auth.onboarding_context import pinned_console_url_from_env

    return pinned_console_url_from_env(environ=session_variables())


def _provider_supports_connection_oidc(
    provider: ProviderConfig, *, pinned_console_url: str | None
) -> bool:
    """Whether ``provider`` may bind to the connection's CLI OIDC session.

    Excludes ``credential_command``, non-Mistral, custom console, custom API
    base, and ``VIBE_CUSTOM_CONSOLE_URL``-pinned setups while still matching a
    default Mistral SaaS provider under an invalid ``VIBE_CLI_OIDC_*`` override
    so fail-closed status and dormant-OIDC sign-out still engage.
    """
    if pinned_console_url is not None or not _has_cli_oidc_provider_shape(provider):
        return False
    if supports_cli_oidc_provider(provider):
        return True
    return _has_invalid_oidc_config() and _targets_default_cli_oidc_destination(
        provider
    )


def _can_clear_invalid_oidc_config(
    provider: ProviderConfig, *, pinned_console_url: str | None
) -> bool:
    """Whether dormant OIDC bundles should be cleared despite an invalid
    ``VIBE_CLI_OIDC_*`` override.
    """
    return (
        _has_invalid_oidc_config()
        and pinned_console_url is None
        and env_auth_mechanism_override(environ=session_variables())
        is not AuthMechanism.API_KEY
        and _has_cli_oidc_provider_shape(provider)
        and _targets_default_cli_oidc_destination(provider)
    )


def _has_unknown_oidc_presence(
    auth: AuthTelemetrySnapshot | None,
    *,
    uses_mistral: bool,
    invalid_oidc_clearable: bool,
    is_extension: bool,
) -> bool:
    if not uses_mistral or invalid_oidc_clearable or auth is None:
        return False
    return (_is_cli_oidc(auth) and auth.selected_credential_presence is None) or (
        is_extension
        and auth.oidc_presence_applicable
        and auth.oidc_credential_presence is None
    )


def _has_invalid_oidc_config() -> bool:
    """Whether ``VIBE_CLI_OIDC_*`` env overrides are syntactically invalid."""
    issuer = os.environ.get("VIBE_CLI_OIDC_ISSUER")
    if issuer is not None:
        try:
            validate_oidc_url(issuer)
        except OidcError:
            return True
    if not oidc_enabled():
        return False
    try:
        OidcConfig.from_env()
    except OidcError:
        return True
    return False


def _should_retry_oidc_sign_out(
    auth: AuthTelemetrySnapshot | None,
    *,
    uses_mistral: bool,
    oidc_selected: bool,
    is_cli: bool,
    is_extension: bool,
    invalid_oidc_clearable: bool,
) -> bool:
    """Whether ``setup/sign-out`` should attempt OIDC cleanup even when no
    readable OIDC session is currently reported (either an invalid
    ``VIBE_CLI_OIDC_*`` override or a prior incomplete Windows sign-out whose
    pending marker hides the remaining legacy Credential Manager copy).
    """
    if not uses_mistral:
        return False
    if invalid_oidc_clearable and (oidc_selected or is_extension):
        return True
    if auth is None:
        return False
    if not (
        oidc_selected or is_cli or (is_extension and auth.oidc_presence_applicable)
    ):
        return False
    return _has_pending_oidc_sign_out()


def _has_pending_oidc_sign_out() -> bool:
    """Whether a previous Windows OIDC sign-out left legacy cleanup pending."""
    from vibe.setup.auth._oidc_credentials import has_pending_oidc_sign_out

    return has_pending_oidc_sign_out()


async def _setup_credential_source(
    provider: ProviderConfig,
    *,
    is_cli: bool,
    is_extension: bool,
    pinned_console_url: str | None,
    auth_context: SetupAuthContext | None,
) -> ProviderCredentialSourceKind | None:
    """Resolve the active credential source for ``setup/status`` aligned with
    the connection's bound auth telemetry.
    """
    if not provider.uses_mistral_connection or not provider.api_key_env_var:
        return await active_credential_source(provider, uses_cli_oidc=False)
    oidc_supported = pinned_console_url is None and supports_cli_oidc_provider(provider)
    if not oidc_supported:
        return await active_credential_source(provider, uses_cli_oidc=False)
    if (is_cli or is_extension) and auth_context is not None:
        auth = await auth_context.on_auth_telemetry(
            provider.api_key_env_var, provider.api_base
        )
        if auth is not None:
            if _is_cli_oidc(auth):
                return (
                    ProviderCredentialSourceKind.CLI_OIDC
                    if auth.selected_credential_presence is True
                    else None
                )
            return await active_credential_source(provider, uses_cli_oidc=False)
    return await active_credential_source(provider)


def _assess_provider(
    provider: ProviderConfig,
    initial_environment: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None = None,
) -> AuthState:
    """Assess the provider in the process or one connection's environment.

    The pre-load capture decides whether a present key is the environment's
    own. A connection gets a private dotenv load, never a process-env write.
    """
    if provider.uses_credential_command:
        return assess_auth_state(provider, environ={})
    resolved_environ: dict[str, str] | None
    if environ is None:
        load_dotenv_values(env_path=GLOBAL_ENV_FILE.path)
        resolved_environ = None
    else:
        resolved_environ = dict(environ)
        load_dotenv_values(env_path=GLOBAL_ENV_FILE.path, environ=resolved_environ)
    return assess_auth_state(
        provider,
        environ=resolved_environ,
        process_env_had_value_before_dotenv_load=bool(
            provider.api_key_env_var
            and initial_environment.get(provider.api_key_env_var)
        ),
    )


def _unknown_oidc_presence() -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.INTERNAL_ERROR,
        "OIDC credential presence is unknown; unlock the keyring and try again",
    )


def _is_cli_oidc(auth: AuthTelemetrySnapshot | None) -> bool:
    telemetry = auth.telemetry if auth is not None else None
    return (
        telemetry is not None
        and telemetry.auth_mechanism == "oidc"
        and telemetry.credential_source == "cli_oidc"
    )


def _auth_status_response(
    provider: ProviderConfig,
    *,
    initial_environment: Mapping[str, str],
    pinned_console_url: str | None,
    environ: Mapping[str, str] | None = None,
) -> SetupAuthStatusResponse:
    state = _assess_provider(provider, initial_environment, environ=environ)
    base_url = provider.browser_auth_base_url
    custom = (
        base_url
        if base_url and base_url != DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL
        else None
    )
    if pinned_console_url is not None:
        custom, locked = pinned_console_url, True
    else:
        locked = False
    return SetupAuthStatusResponse(
        authenticated=state.can_use_active_provider,
        auth_state=cast(
            Literal[
                "signed_out",
                "auth_not_required",
                "os_keyring",
                "vibe_home_env_file",
                "process_env",
                "unsupported_provider",
            ],
            state.kind.value,
        ),
        auth_mechanism=(
            "api_key"
            if state.can_use_active_provider and state.kind in _API_KEY_AUTH_STATES
            else None
        ),
        sign_out_available=state.sign_out_available,
        custom_domain=custom,
        custom_domain_locked=locked,
    )


def _pin_provider_to_console_url(provider: ProviderConfig, pin: str) -> ProviderConfig:
    """The provider's browser-auth URLs pinned to the admin console URL.

    A split-horizon API base configured for the pinned console is preserved;
    otherwise the API base is the pin's own `/api` (single host, no origin
    rewrite).
    """
    from vibe.setup.auth.onboarding_context import (
        browser_auth_requires_origin_rewrite,
        pinned_console_api_base,
        resolve_browser_auth_urls,
    )

    browser_base, browser_api_base = resolve_browser_auth_urls(
        pin, pinned_console_api_base(provider, pin)
    )
    return provider.model_copy(
        update={
            "browser_auth_base_url": browser_base,
            "browser_auth_api_base_url": browser_api_base,
            "browser_auth_allow_origin_rewrite": browser_auth_requires_origin_rewrite(
                browser_base, browser_api_base
            ),
        }
    )


def _pinned_console_account_base(provider: ProviderConfig, pin: str) -> str:
    """The console URL to persist under a pin: the CLI-reachable account base
    of the pinned provider — the pin itself for a single-host console, the
    preserved split API base's origin otherwise.
    """
    from vibe.setup.auth.onboarding_context import browser_auth_account_base

    return browser_auth_account_base(
        provider.browser_auth_base_url or pin, provider.browser_auth_api_base_url
    )


def _merged_provider(
    config: VibeConfigSchema, view: SetupProviderView | None
) -> tuple[ProviderConfig, bool]:
    """The provider to persist, and whether the wizard's view drifted it.

    The view's fields are merged onto the full resolved provider of the same
    name so the settings the wizard never touches (backend, api_style, ...)
    survive; an unknown name starts a fresh provider. Without a view the
    active provider is passed through untouched, mirroring the wizard's
    always-include-the-provider request.

    A provider with ``preserve_api_base = true`` keeps its configured
    ``api_base``: the wizard view may carry a whoami-overwritten base from
    the client's tenant resolution, and the operator pinned the configured
    one.
    """
    if view is None:
        return _seed_provider(config), False
    fields = {
        "api_base": view.api_base,
        "api_key_env_var": view.api_key_env_var,
        "browser_auth_base_url": view.browser_auth_base_url,
        "browser_auth_api_base_url": view.browser_auth_api_base_url,
        "browser_auth_allow_origin_rewrite": view.browser_auth_allow_origin_rewrite,
    }
    current = next(
        (provider for provider in config.providers if provider.name == view.name), None
    )
    if current is None:
        return ProviderConfig(name=view.name, **fields), True
    # The wizard was seeded with URLs derived from console_base_url: confirming
    # them is not a change.
    current = with_console_sign_in_urls(current, config.console_base_url)
    if current.preserve_api_base:
        fields.pop("api_base", None)
    merged = current.model_copy(update=fields)
    return merged, merged != current


def _persist_failures(result: ProviderCredentialsPersistResult) -> list[str]:
    failures = []
    if not result.provider:
        failures.append("provider")
    if result.console_base_url is False:
        failures.append("console_base_url")
    if result.vibe_base_url is False:
        failures.append("vibe_base_url")
    return failures


def _launch_context(client_info: ClientInfo) -> LaunchContext:
    """The wizard's launch context, built from the initialize handshake.

    ``ClientInfo`` carries the entrypoint and client identity; the agent
    version is this server's, exactly as in Python where the wizard and the
    engine share one distribution.
    """
    return LaunchContext(
        agent_entrypoint=client_info.entrypoint,
        agent_version=__version__,
        client_name=client_info.name,
        client_version=client_info.version,
        terminal_emulator=client_info.terminal_emulator,
    )


def _store_response(outcome: str) -> SetupStoreCredentialResponse:
    if outcome == "completed":
        return SetupStoreCredentialResponse(outcome="completed")
    if outcome.startswith("env_var_error:"):
        return SetupStoreCredentialResponse(
            outcome="env_var_error", detail=outcome.removeprefix("env_var_error:")
        )
    if outcome.startswith("save_error:"):
        return SetupStoreCredentialResponse(
            outcome="save_error", detail=outcome.removeprefix("save_error:")
        )
    # Never silent: an outcome outside the contract is a server bug, not a
    # shape the client should have to guess at.
    raise RuntimeError(f"Unexpected API key persist outcome: {outcome}")
