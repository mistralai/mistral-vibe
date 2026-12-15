"""Server-owned eligibility rules for the Phase 1 CLI OIDC soft-migration prompt."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from vibe.app_server.models import AccountPlanKind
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
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    env_auth_mechanism_override,
    is_ci_env,
    read_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    oidc_enabled,
    resolve_oidc_flow,
)
from vibe.setup.auth.onboarding_context import pinned_console_url_from_env
from vibe.utils.session_environment import session_variables
from vibe.utils.token_store import (
    TokenStoreError,
    TokenStoreKind,
    configured_token_store,
)

if TYPE_CHECKING:
    from vibe.core.config import ProviderConfig, VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.setup.auth.whoami import WhoAmIResult

OIDC_MIGRATION_ENV_VAR = "VIBE_CLI_OIDC_MIGRATION_ENABLED"
OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR = "VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG"
_TRUTHY_ENV_VALUES = frozenset({"1", "true"})
_TRUTHY_VARIANT_VALUES = frozenset({"1", "true", "on"})
_ELIGIBLE_API_KEY_SOURCES = frozenset({
    ProviderCredentialSourceKind.OS_KEYRING,
    ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
    ProviderCredentialSourceKind.PROCESS_ENV,
})
_VIBE_API_KEY_SCOPES = frozenset({"vibe"})
_PAYG_ELIGIBLE_API_KEY_SCOPES = frozenset({"vibe", "workspace"})


def _is_eligible_api_key(whoami: WhoAmIResult, *, include_payg: bool) -> bool:
    """Whether ``whoami`` identifies an API key eligible for OIDC soft migration.

    Prefers the explicit ``api_key_scope`` field when the backend provides it,
    decoupling key-scope classification from ``plan_type``:
    - ``include_payg=False``: only ``"vibe"`` keys are eligible.
    - ``include_payg=True``: ``"vibe"`` and ``"workspace"`` keys are eligible.
    - ``"codestral"``, ``"admin"``, any unknown scope, or a present-but-malformed
      non-string wire value (normalized to ``"unknown"``) always fails closed.

    Falls back to ``plan_type`` only when ``api_key_scope`` is absent / ``None``
    / blank (older backends or self-hosted skew per ADR 0014): ``CHAT`` only by
    default, or ``CHAT`` and ``API`` when ``include_payg=True``.
    """
    scope = (whoami.api_key_scope or "").strip().lower()
    if scope:
        source = "scope"
        eligible_scopes = (
            _PAYG_ELIGIBLE_API_KEY_SCOPES if include_payg else _VIBE_API_KEY_SCOPES
        )
        eligible = scope in eligible_scopes
    else:
        source = "plan_type_fallback"
        eligible = whoami.plan_type is AccountPlanKind.CHAT or (
            include_payg and whoami.plan_type is AccountPlanKind.API
        )
    logger.debug(
        "OIDC migration API key eligibility: source=%s scope=%s plan_type=%s include_payg=%s eligible=%s",
        source,
        scope or None,
        whoami.plan_type.value,
        include_payg,
        eligible,
    )
    return eligible


@dataclass(frozen=True, slots=True)
class OidcMigrationEligibility:
    """Result of server-side OIDC migration eligibility re-evaluation."""

    eligible: bool
    expected_customer_id: str | None = None
    expected_organization_id: str | None = None
    expected_workspace_id: str | None = None
    is_process_env: bool = False


def _growthbook_variants_from_orchestrator(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
) -> Mapping[str, object] | None:
    if orchestrator is None:
        return None
    from vibe.core.config.layers.growthbook import GrowthbookLayer

    try:
        layer = orchestrator.get_layer(GrowthbookLayer.NAME)
    except KeyError:
        return None
    return layer.variants if isinstance(layer, GrowthbookLayer) else None


def _boolean_rollout_flag(
    *,
    env_var: str,
    experiment: ExperimentName,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    env = session_variables() if environ is None else environ
    override = env.get(env_var)
    if override is not None and override.strip():
        return override.strip().lower() in _TRUTHY_ENV_VALUES
    resolved_variants = (
        variants
        if variants is not None
        else _growthbook_variants_from_orchestrator(orchestrator)
    )
    if not resolved_variants:
        return False
    value = resolved_variants.get(experiment.value)
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_VARIANT_VALUES
    return False


def oidc_migration_rollout_enabled(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether the separate OIDC soft-migration rollout gate is enabled.

    An explicit ``VIBE_CLI_OIDC_MIGRATION_ENABLED`` env var overrides GrowthBook
    (``1``/``true`` enables, ``0``/``false`` or any unrecognized non-empty value
    disables). Otherwise the ``vibe_cli_oidc_migration`` GrowthBook flag decides
    (defaulting to ``False``).
    """
    return _boolean_rollout_flag(
        env_var=OIDC_MIGRATION_ENV_VAR,
        experiment=ExperimentName.OIDC_MIGRATION,
        orchestrator=orchestrator,
        variants=variants,
        environ=environ,
    )


def oidc_migration_include_payg_enabled(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether PAYG (``AccountPlanKind.API``) users are opted into OIDC soft migration.

    An explicit ``VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG`` env var overrides
    GrowthBook (``1``/``true`` enables, ``0``/``false`` or any unrecognized
    non-empty value disables). Otherwise the
    ``vibe_cli_oidc_migration_include_payg`` GrowthBook flag decides
    (defaulting to ``False``).
    """
    return _boolean_rollout_flag(
        env_var=OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR,
        experiment=ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG,
        orchestrator=orchestrator,
        variants=variants,
        environ=environ,
    )


def _matches_optional_url(value: str | None, expected: str) -> bool:
    return value is None or value.rstrip("/") == expected


def _is_public_mistral_saas_provider(
    config: VibeConfigSchema,
    provider: ProviderConfig,
    whoami: WhoAmIResult,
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
        and _matches_optional_url(whoami.api_base, DEFAULT_MISTRAL_SERVER_URL)
        and _matches_optional_url(whoami.vibe_base, DEFAULT_VIBE_BASE_URL)
        and _matches_optional_url(
            provider.browser_auth_base_url, DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL
        )
        and _matches_optional_url(
            provider.browser_auth_api_base_url,
            DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
        )
    )


def _has_valid_public_oidc_config() -> bool:
    try:
        oidc_config = OidcConfig.from_env(require_flag=False)
        resolve_oidc_flow()
    except OidcError:
        return False
    return oidc_config.audience.rstrip("/") == DEFAULT_MISTRAL_SERVER_URL


def _has_persistent_token_store() -> bool:
    try:
        return configured_token_store() is not TokenStoreKind.MEMORY
    except TokenStoreError:
        return False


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


def _passes_sync_eligibility(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    whoami: WhoAmIResult | None,
    auth_mechanism: AuthMechanism | None,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    return (
        client_entrypoint == "cli"
        and oidc_enabled()
        and oidc_migration_rollout_enabled(
            orchestrator, variants=growthbook_variants, environ=environ
        )
        and not is_ci_env(environ)
        and env_auth_mechanism_override(environ) is not AuthMechanism.API_KEY
        and auth_mechanism is AuthMechanism.API_KEY
        and read_persisted_auth_mechanism() is not AuthMechanism.OIDC
        and whoami is not None
        and _is_eligible_api_key(
            whoami,
            include_payg=oidc_migration_include_payg_enabled(
                orchestrator, variants=growthbook_variants, environ=environ
            ),
        )
        and (whoami.organization_kind or "").strip().upper() != "P"
        and _is_public_mistral_saas_provider(
            config, provider, whoami, pinned_console_url=pinned_console_url_from_env()
        )
        and not _has_non_mistral_provider_reusing_mistral_api_key(config, provider)
        and _has_valid_public_oidc_config()
        and _has_persistent_token_store()
    )


async def evaluate_oidc_migration_eligibility(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    whoami: WhoAmIResult | None,
    auth_mechanism: AuthMechanism | None,
    credential_source: ProviderCredentialSourceKind | None = None,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff this CLI user should be offered the soft OIDC migration prompt."""
    if not _passes_sync_eligibility(
        client_entrypoint=client_entrypoint,
        config=config,
        provider=provider,
        whoami=whoami,
        auth_mechanism=auth_mechanism,
        orchestrator=orchestrator,
        growthbook_variants=growthbook_variants,
        environ=environ,
    ):
        return False
    source = credential_source
    if source is None:
        from vibe.app_server._provider_auth import active_credential_source

        source = await active_credential_source(provider, uses_cli_oidc=False)
    return source in _ELIGIBLE_API_KEY_SOURCES


__all__ = [
    "OIDC_MIGRATION_ENV_VAR",
    "OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR",
    "OidcMigrationEligibility",
    "evaluate_oidc_migration_eligibility",
    "is_ci_env",
    "oidc_migration_include_payg_enabled",
    "oidc_migration_rollout_enabled",
]
