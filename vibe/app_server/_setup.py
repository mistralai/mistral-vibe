"""Session-less ``setup/*`` methods for the pre-session host surface.

These serve a thin client's onboarding wizard exactly the way ``vibe/setup``
serves Python's in-process one: no session is opened, no trust gate fires,
and no runtime is built. Every write reuses the Python setup internals, so the
semantics stay identical to the in-process wizard.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from vibe import __version__
from vibe.app_server._dispatch import RequestFailure, method_not_found
from vibe.app_server._model import ProtocolModel, validate_wire
from vibe.app_server._provider_auth import active_credential_source
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    SetupLoadCredentialParams,
    SetupProviderView,
    SetupStatusParams,
    SetupStatusResponse,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
    SetupSubmitChoicesParams,
    SetupSubmitChoicesResponse,
)
from vibe.core.config import (
    DEFAULT_ACTIVE_MODEL_CONFIG,
    DEFAULT_PROVIDERS,
    ProviderConfig,
    VibeConfigSchema,
    build_default_orchestrator,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.telemetry.types import LaunchContext
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import AuthMechanism, has_configured_cli_oidc
from vibe.setup.auth._oidc_config import oidc_enabled
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
    load_api_key,
    persist_api_key,
    persist_provider_credentials,
    resolve_api_key_provider,
)
from vibe.setup.auth.onboarding_context import (
    configured_active_provider_or_reason,
    pinned_console_api_base,
    provider_on_console,
    resolve_active_provider,
    with_console_sign_in_urls,
)
from vibe.utils.api_keys import has_resolved_credential

if TYPE_CHECKING:
    from vibe.app_server._connection_protocol import ClientInfo

# Only written by the wizard path.
_THEME_FIELD = "/theme"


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
    ) -> ProtocolModel:
        match method:
            case "setup/status":
                params = validate_wire(SetupStatusParams, raw_params)
                response = await self._status(params)
            case "setup/store-credential":
                params = validate_wire(SetupStoreCredentialParams, raw_params)
                response = await self._store_credential(
                    params,
                    client_info,
                    on_auth_mechanism_selected=on_auth_mechanism_selected,
                )
            case "setup/load-credential":
                params = validate_wire(SetupLoadCredentialParams, raw_params)
                response = await self._load_credential(params)
            case "setup/submit-choices":
                params = validate_wire(SetupSubmitChoicesParams, raw_params)
                response = await self._submit_choices(params)
            case _:
                raise method_not_found(method)
        return response

    async def _orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]:
        # The same source Python's run_cli seeds the wizard from: the fully
        # resolved schema of the default orchestrator, never raw TOML.
        return await build_default_orchestrator(harness_files=self._harness_files)

    async def _status(self, params: SetupStatusParams) -> SetupStatusResponse:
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
        env_var = provider.api_key_env_var
        offered, offered_urls_derived = _offered_mistral_provider(config, provider)
        flag_enabled = oidc_enabled()
        allow_api_key_setup = _allow_mistral_api_key_setup(flag_enabled=flag_enabled)
        return SetupStatusResponse(
            provider=_provider_view(provider),
            console_base_url=config.console_base_url,
            vibe_base_url=config.vibe_base_url,
            active_model=_active_model(config),
            theme=config.theme,
            supports_browser_sign_in=provider.supports_browser_sign_in,
            # An empty env var names no secret to resolve, exactly as
            # require_active_provider_api_key skips such providers.
            has_api_key=not env_var or has_resolved_credential(env_var),
            enable_system_trust_store=config.enable_system_trust_store,
            pinned_console_url=_pinned_console_url(),
            sign_in_urls_derived=provider != configured,
            mistral_provider=_provider_view(offered) if offered is not None else None,
            mistral_sign_in_urls_derived=offered_urls_derived,
            oidc_enabled=flag_enabled,
            allow_mistral_api_key_setup=(allow_api_key_setup if flag_enabled else None),
            active_credential_source=await active_credential_source(provider),
            mistral_active_credential_source=(
                await active_credential_source(offered) if offered is not None else None
            ),
        )

    async def _store_credential(
        self,
        params: SetupStoreCredentialParams,
        client_info: ClientInfo,
        *,
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
    ) -> SetupStoreCredentialResponse:
        orchestrator = await self._credential_orchestrator(params)
        provider = _named_provider(orchestrator.config, params.provider)
        target_provider = resolve_api_key_provider(provider)
        # While the experimental OIDC flag is on without a persisted API-key
        # setup, keep rejecting Mistral API-key writes when OIDC is active.
        if (
            target_provider.api_key_env_var == "MISTRAL_API_KEY"
            and not _allow_mistral_api_key_setup()
        ):
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "OIDC mode requires browser sign-in; disable VIBE_CLI_OIDC_ENABLED to use an API key",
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
        )
        response = _store_response(outcome)
        if (
            response.outcome == "completed"
            and target_provider.backend == Backend.MISTRAL
            and (
                not target_provider.api_key_env_var
                or target_provider.api_key_env_var == "MISTRAL_API_KEY"
            )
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


def _allow_mistral_api_key_setup(*, flag_enabled: bool | None = None) -> bool:
    """Whether ``setup/store-credential`` accepts a Mistral API key.

    Checks the configured CLI mechanism rather than the ephemeral shell-key
    override so an exported ``MISTRAL_API_KEY`` cannot unlock API-key setup or
    overwrite persisted ``oidc`` while ``VIBE_CLI_OIDC_ENABLED`` is on.
    """
    enabled = oidc_enabled() if flag_enabled is None else flag_enabled
    return not (enabled and has_configured_cli_oidc())


def _seed_provider(config: VibeConfigSchema) -> ProviderConfig:
    """The wizard's provider: the canonical rule `OnboardingContext` uses."""
    return resolve_active_provider(config)


def _provider_view(provider: ProviderConfig) -> SetupProviderView:
    return SetupProviderView(
        name=provider.name,
        api_base=provider.api_base,
        api_key_env_var=provider.api_key_env_var,
        browser_auth_base_url=provider.browser_auth_base_url,
        browser_auth_api_base_url=provider.browser_auth_api_base_url,
        browser_auth_allow_origin_rewrite=provider.browser_auth_allow_origin_rewrite,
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

    return pinned_console_url_from_env()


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
