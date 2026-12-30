"""Server-owned 401 -> OIDC sign-in recovery eligibility and error clarity."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import contextlib
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING

from vibe.app_server.models import (
    OidcRecoveryKind,
    PublicError,
    PublicSessionState,
    PublicTurn,
    PublicTurnStatus,
    TurnErrorCode,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config._defaults import (
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_API_BASE,
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_MISTRAL_SERVER_URL,
    DEFAULT_VIBE_BASE_URL,
)
from vibe.core.experiments.active import ExperimentName
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    env_auth_mechanism_override,
    has_explicit_shell_api_key,
    is_ci_env,
    is_shell_api_key_ignored,
)
from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    oidc_enabled,
    resolve_oidc_flow,
)
from vibe.setup.auth._oidc_migration import _boolean_rollout_flag, _is_eligible_api_key
from vibe.setup.auth.onboarding_context import pinned_console_url_from_env
from vibe.utils.token_store import (
    TokenStoreError,
    TokenStoreKind,
    configured_token_store,
)

if TYPE_CHECKING:
    from vibe.core.config import ProviderConfig, VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.setup.auth.whoami import ApiKeyScopeClassification, WhoAmIResult
    from vibe.utils.session_environment import SessionEnvironment

OIDC_RECOVERY_ENV_VAR = "VIBE_CLI_OIDC_RECOVERY_ENABLED"

_ELIGIBLE_STORED_API_KEY_SOURCES = frozenset({
    ProviderCredentialSourceKind.OS_KEYRING,
    ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
})
_CLI_OIDC_UNAUTHORIZED_REASONS = frozenset({
    "expired",
    "reauthentication_required",
    "rejected",
    "missing",
})
_SIGN_IN_PHRASES = ("sign-in", "sign in", "signed in")
_CONFLICTING_AUTH_MARKER = "conflicting authentication configuration"
_GENERIC_INVALID_API_KEY_MESSAGES = frozenset({
    "invalid api key",
    "invalid api key.",
    "invalid api key. please check your api key and try again.",
})
_SIGN_IN_EXPIRED_OR_REVOKED_TEMPLATE = (
    "Your Mistral sign-in has expired or was revoked. "
    "Sign in again (or run `vibe --setup`), then retry "
    "(or export {env_var} in the environment for unattended runs)."
)
_SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_TEMPLATE = (
    "Your Mistral sign-in has expired or was revoked. "
    "Sign in again (or run `vibe --setup`), then retry "
    "(or use your shell {env_var} with `VIBE_AUTH_MECHANISM=api_key` for one run "
    "or `/logout`)."
)
CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE = (
    _SIGN_IN_EXPIRED_OR_REVOKED_TEMPLATE.format(env_var=DEFAULT_MISTRAL_API_ENV_KEY)
)
CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_MESSAGE = (
    _SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_TEMPLATE.format(
        env_var=DEFAULT_MISTRAL_API_ENV_KEY
    )
)


def oidc_recovery_rollout_enabled(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether the separate 401 -> OIDC recovery prompt rollout gate is enabled.

    An explicit ``VIBE_CLI_OIDC_RECOVERY_ENABLED`` env var overrides GrowthBook
    (``1``/``true`` enables, ``0``/``false`` or any unrecognized non-empty value
    disables). Otherwise the ``vibe_cli_oidc_recovery`` GrowthBook flag decides,
    defaulting to ``False`` (failing closed when unread or missing).
    """
    return _boolean_rollout_flag(
        env_var=OIDC_RECOVERY_ENV_VAR,
        experiment=ExperimentName.OIDC_RECOVERY,
        orchestrator=orchestrator,
        variants=variants,
        environ=environ,
    )


def _unauthorized_http_status(error: PublicError) -> int | None:
    """Read HTTP status for auth-401 detection, including runtime ``status_code`` keys."""
    status = error.http_status()
    if status is not None:
        return status
    details = error.details if isinstance(error.details, dict) else {}
    for key in ("status_code", "statusCode"):
        value = details.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def is_unauthorized_turn_error(error: PublicError, *, uses_cli_oidc: bool) -> bool:
    """Whether ``error`` represents an HTTP 401 or rejected/expired credential.

    Excludes HTTP 403 (forbidden account/model request), missing API keys in
    API-key mode, ``reason == "invalid"`` (OIDC unsupported on a custom
    ``api_base``), and per-run conflicting-credential errors.
    """
    if error.code not in {TurnErrorCode.INVALID_API_KEY, TurnErrorCode.SIGN_IN_EXPIRED}:
        return False
    if _CONFLICTING_AUTH_MARKER in error.message.lower():
        return False
    status = _unauthorized_http_status(error)
    if status is not None:
        return status == HTTPStatus.UNAUTHORIZED
    details = error.details if isinstance(error.details, dict) else {}
    reason = details.get("reason")
    if not isinstance(reason, str):
        return False
    if uses_cli_oidc:
        return reason in _CLI_OIDC_UNAUTHORIZED_REASONS
    return reason == "rejected"


def refine_cli_oidc_turn_error(
    error: PublicError,
    *,
    env_var: str = DEFAULT_MISTRAL_API_ENV_KEY,
    environ: Mapping[str, str] | None = None,
) -> PublicError:
    """Ensure a ``cli_oidc`` 401 turn error reports ``sign_in_expired`` and clear wording.

    Preserves the original upstream error message in ``details["originalMessage"]``
    and appends non-generic causes to the user-facing message so wrong-org or
    gateway 401 causes are never dropped from the transcript.
    """
    original = error.message.strip()
    lowered = original.lower()
    needs_message_fix = "invalid api key" in lowered or not any(
        phrase in lowered for phrase in _SIGN_IN_PHRASES
    )
    if not needs_message_fix:
        return error.model_copy(update={"code": TurnErrorCode.SIGN_IN_EXPIRED})

    base_message = (
        _SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_TEMPLATE.format(env_var=env_var)
        if is_shell_api_key_ignored(env_var, environ=environ)
        else _SIGN_IN_EXPIRED_OR_REVOKED_TEMPLATE.format(env_var=env_var)
    )
    message = (
        f"{base_message} Cause: {original}"
        if original and lowered not in _GENERIC_INVALID_API_KEY_MESSAGES
        else base_message
    )
    details = dict(error.details) if isinstance(error.details, dict) else {}
    if original and "originalMessage" not in details:
        details["originalMessage"] = original
    update: dict[str, object] = {
        "code": TurnErrorCode.SIGN_IN_EXPIRED,
        "message": message,
    }
    if details:
        update["details"] = details
    return error.model_copy(update=update)


def _matches_optional_url(value: str | None, expected: str) -> bool:
    return value is None or value.rstrip("/") == expected


def _is_public_mistral_saas_provider(
    config: VibeConfigSchema,
    provider: ProviderConfig,
    *,
    pinned_console_url: str | None,
) -> bool:
    return (
        provider.backend is Backend.MISTRAL
        and provider.uses_mistral_connection
        and provider.api_key_env_var == DEFAULT_MISTRAL_API_ENV_KEY
        and not provider.preserve_api_base
        and pinned_console_url is None
        and provider.api_base.rstrip("/") == DEFAULT_MISTRAL_API_BASE
        and config.console_base_url.rstrip("/") == DEFAULT_CONSOLE_BASE_URL
        and _matches_optional_url(config.vibe_base_url, DEFAULT_VIBE_BASE_URL)
        and _matches_optional_url(
            provider.browser_auth_base_url, DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL
        )
        and _matches_optional_url(
            provider.browser_auth_api_base_url,
            DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
        )
    )


def _has_non_mistral_provider_reusing_mistral_api_key(
    config: VibeConfigSchema, provider: ProviderConfig
) -> bool:
    return any(
        other is not provider
        and other.name != provider.name
        and other.api_key_env_var == DEFAULT_MISTRAL_API_ENV_KEY
        and not other.uses_mistral_connection
        for other in config.providers
    )


def _has_valid_public_oidc_config(*, environ: Mapping[str, str] | None = None) -> bool:
    try:
        oidc_config = OidcConfig.from_env()
        resolve_oidc_flow(environ=environ)
    except OidcError:
        return False
    return oidc_config.audience.rstrip("/") == DEFAULT_MISTRAL_SERVER_URL


def _has_persistent_token_store() -> bool:
    try:
        return configured_token_store() is not TokenStoreKind.MEMORY
    except TokenStoreError:
        return False


def _is_eligible_stored_api_key_metadata(
    metadata: WhoAmIResult | ApiKeyScopeClassification | None,
) -> bool:
    """Whether cached ``whoami`` or persisted key-scope classification confirms
    a legacy public SaaS Vibe-scoped API key.
    """
    if metadata is None:
        return False
    return (
        _is_eligible_api_key(metadata, include_payg=False)
        and (metadata.organization_kind or "").strip().upper() != "P"
        and _matches_optional_url(metadata.api_base, DEFAULT_MISTRAL_SERVER_URL)
        and _matches_optional_url(metadata.vibe_base, DEFAULT_VIBE_BASE_URL)
    )


def _explicit_recovery_disabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``VIBE_CLI_OIDC_RECOVERY_ENABLED`` explicitly disables recovery."""
    import os

    env = os.environ if environ is None else environ
    raw = env.get(OIDC_RECOVERY_ENV_VAR)
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in {"1", "true", "yes", "on"}


def _passes_common_recovery_gates(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    environ: Mapping[str, str] | None = None,
) -> bool:
    return (
        client_entrypoint == "cli"
        and oidc_enabled(environ=environ)
        and not is_ci_env(environ)
        and env_auth_mechanism_override(environ) is not AuthMechanism.API_KEY
        and _is_public_mistral_saas_provider(
            config,
            provider,
            pinned_console_url=pinned_console_url_from_env(environ=environ),
        )
        and not _has_non_mistral_provider_reusing_mistral_api_key(config, provider)
        and _has_valid_public_oidc_config(environ=environ)
        and _has_persistent_token_store()
    )


def evaluate_expired_cli_oidc_recovery_eligibility(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    environ: Mapping[str, str] | None = None,
) -> OidcRecoveryKind | None:
    """Return ``EXPIRED_SIGN_IN`` when an interactive CLI session has an
    expired CLI OIDC sign-in (tokens cleared after ``invalid_grant``).

    Unlike ``evaluate_oidc_recovery_eligibility`` (which gates stored API-key
    401 recovery behind the ``vibe_cli_oidc_recovery`` GrowthBook flag), this
    applies when the user is already in CLI OIDC mode with no stored tokens
    — where GrowthBook cannot fetch remote variants without a credential.
    An explicit ``VIBE_CLI_OIDC_RECOVERY_ENABLED=0`` still disables it, and
    every surface/provider/CI/store safety gate still applies.
    """
    if _explicit_recovery_disabled(environ) or not _passes_common_recovery_gates(
        client_entrypoint=client_entrypoint,
        config=config,
        provider=provider,
        environ=environ,
    ):
        return None
    return OidcRecoveryKind.EXPIRED_SIGN_IN


def cli_login_unavailable_reason(
    *, config: VibeConfigSchema | None, environ: Mapping[str, str] | None = None
) -> str | None:
    """Return a user-facing explanation if interactive ``/login`` cannot run,
    or ``None`` when in-app OIDC sign-in is available.
    """
    if not oidc_enabled(environ=environ):
        return (
            "In-app `/login` requires Mistral account sign-in (OIDC), which is "
            "unavailable for the configured issuer (set `VIBE_CLI_OIDC_CLIENT_ID` "
            "or unset `VIBE_CLI_OIDC_ISSUER`). Run `vibe --setup` to configure "
            "authentication."
        )
    if env_auth_mechanism_override(environ) is AuthMechanism.API_KEY:
        return (
            "In-app `/login` is unavailable while `VIBE_AUTH_MECHANISM=api_key` "
            "is set. Unset `VIBE_AUTH_MECHANISM` or run `vibe --setup`."
        )
    from vibe.utils.session_environment import session_variables

    pinned_console_url = pinned_console_url_from_env(
        environ=session_variables() if environ is None else environ
    )
    if pinned_console_url is not None:
        return (
            "In-app `/login` is only available for public Mistral accounts; "
            "your configuration uses a custom or self-hosted provider. "
            "Run `vibe --setup` to configure authentication."
        )
    if config is not None:
        provider = config.get_mistral_provider()
        if provider is None or not _is_public_mistral_saas_provider(
            config, provider, pinned_console_url=pinned_console_url
        ):
            return (
                "In-app `/login` is only available for public Mistral accounts; "
                "your configuration uses a custom or self-hosted provider. "
                "Run `vibe --setup` to configure authentication."
            )
    return None


def _passes_sync_recovery_gates(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    return oidc_recovery_rollout_enabled(
        orchestrator, variants=growthbook_variants, environ=environ
    ) and _passes_common_recovery_gates(
        client_entrypoint=client_entrypoint,
        config=config,
        provider=provider,
        environ=environ,
    )


def _has_eligible_stored_api_key_evidence(
    whoami: WhoAmIResult | ApiKeyScopeClassification | None,
    recorded_recovery: OidcRecoveryKind | None,
) -> bool:
    if whoami is not None:
        return _is_eligible_stored_api_key_metadata(whoami)
    return recorded_recovery is OidcRecoveryKind.STORED_API_KEY


async def _evaluate_recovery_after_sync_gates(
    *,
    provider: ProviderConfig,
    uses_cli_oidc: bool,
    whoami: WhoAmIResult | ApiKeyScopeClassification | None,
    recorded_recovery: OidcRecoveryKind | None = None,
    credential_source: ProviderCredentialSourceKind | None,
    environ: Mapping[str, str] | None,
) -> OidcRecoveryKind | None:
    if uses_cli_oidc:
        return OidcRecoveryKind.EXPIRED_SIGN_IN
    if has_explicit_shell_api_key(
        DEFAULT_MISTRAL_API_ENV_KEY, environ=environ
    ) or not _has_eligible_stored_api_key_evidence(whoami, recorded_recovery):
        return None
    source = credential_source
    if source is None:
        from vibe.app_server._provider_auth import active_credential_source

        source = await active_credential_source(provider, uses_cli_oidc=False)
    if source in _ELIGIBLE_STORED_API_KEY_SOURCES:
        return OidcRecoveryKind.STORED_API_KEY
    return None


async def evaluate_oidc_recovery_eligibility(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    uses_cli_oidc: bool,
    whoami: WhoAmIResult | ApiKeyScopeClassification | None = None,
    recorded_recovery: OidcRecoveryKind | None = None,
    credential_source: ProviderCredentialSourceKind | None = None,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> OidcRecoveryKind | None:
    """Return the interactive 401 -> OIDC recovery kind, or ``None`` if ineligible.

    Eligible only behind the ``vibe_cli_oidc_recovery`` rollout gate for
    interactive CLI on public Mistral SaaS when the rejected credential is
    either an expired/revoked ``cli_oidc`` session or a locally stored
    (``os_keyring`` / ``vibe_home_env_file``) legacy Vibe-scoped Mistral API
    key confirmed by cached ``whoami``, the persisted principal-keyed key-scope
    classification record (outliving the 6h ``whoami`` cache TTL and surviving
    startup 401 ``whoami`` clears), or in-session recovery eligibility recorded
    before a startup ``account/read`` 401 cleared that cache. Explicitly
    excludes PAYG/workspace, codestral, admin, unknown, private-org, custom-
    tenant, and unseen API keys, as well as ``PROCESS_ENV`` shell keys, CI,
    non-CLI entrypoints (Desktop, ACP, programmatic), custom/self-hosted/
    third-party providers, disabled OIDC, and ``VIBE_AUTH_MECHANISM=api_key``.
    """
    if not _passes_sync_recovery_gates(
        client_entrypoint=client_entrypoint,
        config=config,
        provider=provider,
        orchestrator=orchestrator,
        growthbook_variants=growthbook_variants,
        environ=environ,
    ):
        return None
    return await _evaluate_recovery_after_sync_gates(
        provider=provider,
        uses_cli_oidc=uses_cli_oidc,
        whoami=whoami,
        recorded_recovery=recorded_recovery,
        credential_source=credential_source,
        environ=environ,
    )


def _failed_root_turn(state: PublicSessionState, session_id: str) -> PublicTurn | None:
    latest = state.latest_turn
    if (
        latest is None
        or not state.turns
        or latest.session_id != session_id
        or latest.status is not PublicTurnStatus.FAILED
    ):
        return None
    return latest


def _enriched_previous_error(
    prev_latest: PublicTurn | None, turn_id: str, *, client_entrypoint: str | None
) -> PublicError | None:
    if (
        prev_latest is None
        or prev_latest.id != turn_id
        or prev_latest.status is not PublicTurnStatus.FAILED
        or prev_latest.error is None
    ):
        return None
    if prev_latest.error.oidc_recovery is not None:
        return prev_latest.error
    if (
        prev_latest.error.code == TurnErrorCode.SIGN_IN_EXPIRED
        and client_entrypoint != "cli"
    ):
        return prev_latest.error
    return None


def _provider_for_turn_error(
    config: VibeConfigSchema, error: PublicError
) -> ProviderConfig | None:
    details = error.details if isinstance(error.details, dict) else {}
    provider_name = details.get("provider")
    if isinstance(provider_name, str) and provider_name:
        return next(
            (
                candidate
                for candidate in config.providers
                if candidate.name == provider_name
            ),
            None,
        )
    try:
        return config.get_active_provider()
    except ValueError:
        return None


def _with_latest_turn_error(
    state: PublicSessionState, error: PublicError
) -> PublicSessionState:
    if not state.turns:
        return state
    updated_turn = state.turns[-1].model_copy(update={"error": error})
    return state.model_copy(update={"turns": [*state.turns[:-1], updated_turn]})


type EnrichedAuthTurnError = tuple[str, str | None, PublicError]

type RecoveryEvidenceProvider = Callable[
    [ProviderConfig],
    Awaitable[
        tuple[WhoAmIResult | ApiKeyScopeClassification | None, OidcRecoveryKind | None]
    ],
]


@dataclass(frozen=True, slots=True)
class AuthTurnEnrichmentContext:
    """Session-scoped collaborators for enriching auth-failed turns."""

    config: VibeConfigSchema
    client_entrypoint: str | None
    uses_cli_oidc_for_provider: Callable[[ProviderConfig], bool]
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None
    recovery_evidence_for_provider: RecoveryEvidenceProvider | None = None
    await_experiments_ready: Callable[[], Awaitable[None]] | None = None
    environment: SessionEnvironment | None = None


async def _compute_enriched_auth_error(
    *, error: PublicError, context: AuthTurnEnrichmentContext
) -> PublicError | None:
    from vibe.utils.session_environment import using_session_environment

    if error.code not in {TurnErrorCode.INVALID_API_KEY, TurnErrorCode.SIGN_IN_EXPIRED}:
        return None
    provider = _provider_for_turn_error(context.config, error)
    if provider is None:
        return None
    uses_cli_oidc = context.uses_cli_oidc_for_provider(provider)
    if not is_unauthorized_turn_error(error, uses_cli_oidc=uses_cli_oidc):
        return None
    environ = None if context.environment is None else context.environment.vars
    updated = (
        refine_cli_oidc_turn_error(
            error,
            env_var=provider.api_key_env_var or DEFAULT_MISTRAL_API_ENV_KEY,
            environ=environ,
        )
        if uses_cli_oidc
        else error
    )
    if (
        context.client_entrypoint == "cli"
        and context.await_experiments_ready is not None
    ):
        await context.await_experiments_ready()
    with (
        using_session_environment(context.environment)
        if context.environment is not None
        else contextlib.nullcontext()
    ):
        if not _passes_sync_recovery_gates(
            client_entrypoint=context.client_entrypoint,
            config=context.config,
            provider=provider,
            orchestrator=context.orchestrator,
            environ=environ,
        ):
            return updated
        whoami: WhoAmIResult | ApiKeyScopeClassification | None = None
        recorded_recovery: OidcRecoveryKind | None = None
        if (
            not uses_cli_oidc
            and context.recovery_evidence_for_provider is not None
            and not has_explicit_shell_api_key(
                DEFAULT_MISTRAL_API_ENV_KEY, environ=environ
            )
        ):
            whoami, recorded_recovery = await context.recovery_evidence_for_provider(
                provider
            )
        recovery = await _evaluate_recovery_after_sync_gates(
            provider=provider,
            uses_cli_oidc=uses_cli_oidc,
            whoami=whoami,
            recorded_recovery=recorded_recovery,
            credential_source=None,
            environ=environ,
        )
    if recovery is not None:
        return updated.model_copy(update={"oidc_recovery": recovery})
    return updated


async def enrich_auth_turn_state(
    *,
    session_id: str,
    previous: PublicSessionState,
    current: PublicSessionState,
    cached: EnrichedAuthTurnError | None,
    context: AuthTurnEnrichmentContext,
) -> tuple[PublicSessionState, EnrichedAuthTurnError | None]:
    """Clarify ``cli_oidc`` 401 turn failures and attach 401 -> OIDC recovery metadata."""
    latest = _failed_root_turn(current, session_id)
    if latest is None or latest.error is None:
        return current, cached
    entrypoint = context.client_entrypoint
    reused = (
        cached[2]
        if cached is not None and cached[0] == latest.id and cached[1] == entrypoint
        else _enriched_previous_error(
            previous.latest_turn, latest.id, client_entrypoint=entrypoint
        )
    )
    if reused is not None:
        updated_state = (
            current
            if reused == latest.error
            else _with_latest_turn_error(current, reused)
        )
        return updated_state, (latest.id, entrypoint, reused)
    updated = await _compute_enriched_auth_error(error=latest.error, context=context)
    if updated is None:
        return current, cached
    next_cached: EnrichedAuthTurnError = (latest.id, entrypoint, updated)
    if updated == latest.error:
        return current, next_cached
    return _with_latest_turn_error(current, updated), next_cached


__all__ = [
    "CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_MESSAGE",
    "CLI_OIDC_SIGN_IN_EXPIRED_OR_REVOKED_SHELL_IGNORED_MESSAGE",
    "OIDC_RECOVERY_ENV_VAR",
    "AuthTurnEnrichmentContext",
    "EnrichedAuthTurnError",
    "cli_login_unavailable_reason",
    "enrich_auth_turn_state",
    "evaluate_expired_cli_oidc_recovery_eligibility",
    "evaluate_oidc_recovery_eligibility",
    "is_unauthorized_turn_error",
    "oidc_recovery_rollout_enabled",
    "refine_cli_oidc_turn_error",
]
