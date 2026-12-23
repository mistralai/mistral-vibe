"""Server-owned eligibility rules for CLI and VS Code OIDC migration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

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
    from vibe.setup.auth.whoami import ApiKeyScopeClassification, WhoAmIResult

type OidcMigrationMode = Literal["soft", "forced"]
type OidcMigrationRolloutMode = Literal["off", "soft", "forced"]

OIDC_MIGRATION_ENV_VAR = "VIBE_CLI_OIDC_MIGRATION_ENABLED"
OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR = "VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG"
OIDC_MIGRATION_MODE_ENV_VAR = "VIBE_CLI_OIDC_MIGRATION_MODE"
VSCODE_OIDC_MIGRATION_MODE_ENV_VAR = "VIBE_VSCODE_OIDC_MIGRATION_MODE"
VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR = "VIBE_EXTENSION_KEY_FALLBACK"
_TRUTHY_ENV_VALUES = frozenset({"1", "true"})
_TRUTHY_VARIANT_VALUES = frozenset({"1", "true", "on"})
_ELIGIBLE_API_KEY_SOURCES = frozenset({
    ProviderCredentialSourceKind.OS_KEYRING,
    ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
    ProviderCredentialSourceKind.PROCESS_ENV,
})
_VIBE_API_KEY_SCOPES = frozenset({"vibe"})
_PAYG_ELIGIBLE_API_KEY_SCOPES = frozenset({"vibe", "workspace"})


def _is_explicit_vibe_api_key(whoami: WhoAmIResult | ApiKeyScopeClassification) -> bool:
    """Whether ``whoami`` explicitly identifies a legacy ``vibe``-scoped API key.

    Prefers the explicit ``is_vibe_api_key`` boolean from ``GET /api/vibe/whoami``
    when present: ``True`` confirms a legacy Vibe key, ``False`` or a malformed
    non-bool value rejects it even if ``api_key_scope`` or ``plan_type`` says
    otherwise. Falls back to ``api_key_scope == "vibe"`` only when
    ``is_vibe_api_key`` is ``None`` (rollout skew). Never infers forced
    eligibility from ``plan_type`` alone.
    """
    if whoami.is_vibe_api_key_malformed:
        return False
    if whoami.is_vibe_api_key is not None:
        return whoami.is_vibe_api_key
    return (whoami.api_key_scope or "").strip().lower() == "vibe"


def _is_eligible_api_key(
    whoami: WhoAmIResult | ApiKeyScopeClassification, *, include_payg: bool
) -> bool:
    """Whether ``whoami`` identifies an API key eligible for OIDC soft migration.

    Precedence:
    1. Present-but-malformed ``is_vibe_api_key`` (non-bool wire value) always
       fails closed regardless of ``plan_type``, ``api_key_scope``, or
       ``include_payg``.
    2. Explicit ``is_vibe_api_key`` boolean from ``GET /api/vibe/whoami``:
       - ``True``: always eligible (legacy Vibe-scoped key).
       - ``False``: ineligible when ``include_payg=False`` (even if
         ``plan_type == CHAT`` or stale ``api_key_scope == "vibe"``). When
         ``include_payg=True``, eligible only for PAYG workspace keys: explicit
         ``api_key_scope == "workspace"`` if ``api_key_scope`` is present, or
         ``plan_type == API`` when ``api_key_scope`` is absent (on
         ``/api/vibe/whoami``, ``API`` is emitted solely for ``workspace`` keys;
         ``codestral`` emits ``MISTRAL_CODE`` and ``admin`` returns 401).
    3. Explicit ``api_key_scope`` when ``is_vibe_api_key`` is ``None`` (rollout
       skew / legacy backends): ``"vibe"`` always, ``"workspace"`` only when
       ``include_payg=True``; ``"codestral"``, ``"admin"``, any unknown scope,
       or a malformed non-string wire value (``"unknown"``) fails closed.
    4. ``plan_type`` fallback when both ``is_vibe_api_key`` and
       ``api_key_scope`` are absent (older/MAIS backends per ADR 0014):
       ``CHAT`` only by default, or ``CHAT`` and ``API`` when
       ``include_payg=True``.
    """
    scope = (whoami.api_key_scope or "").strip().lower()
    if whoami.is_vibe_api_key_malformed:
        source = "is_vibe_api_key_malformed"
        eligible = False
    elif whoami.is_vibe_api_key is True:
        source = "is_vibe_api_key"
        eligible = True
    elif whoami.is_vibe_api_key is False:
        source = "is_vibe_api_key"
        if not include_payg:
            eligible = False
        elif scope:
            eligible = scope == "workspace"
        else:
            eligible = whoami.plan_type is AccountPlanKind.API
    elif scope:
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
        "OIDC migration API key eligibility: source=%s is_vibe_api_key=%s scope=%s plan_type=%s include_payg=%s eligible=%s",
        source,
        whoami.is_vibe_api_key,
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


def _growthbook_state_from_orchestrator(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
) -> tuple[Mapping[str, object] | None, bool]:
    if orchestrator is None:
        return None, False
    from vibe.core.config.layers.growthbook import GrowthbookLayer

    try:
        layer = orchestrator.get_layer(GrowthbookLayer.NAME)
    except KeyError:
        return None, False
    if not isinstance(layer, GrowthbookLayer):
        return None, False
    return layer.variants, layer.from_cache


def _growthbook_variants_from_orchestrator(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
) -> Mapping[str, object] | None:
    variants, _ = _growthbook_state_from_orchestrator(orchestrator)
    return variants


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


def _has_extension_key_fallback(environ: Mapping[str, str] | None = None) -> bool:
    env = session_variables() if environ is None else environ
    raw = env.get(VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR, "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def is_vscode_migration_entrypoint(
    client_entrypoint: str | None, *, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether ``client_entrypoint`` identifies a VS Code extension connection
    eligible for the VS Code OIDC forced-migration rollout (either dedicated
    ``"vscode"`` or transitional ``1.30.x`` ``"desktop"`` +
    ``VIBE_EXTENSION_KEY_FALLBACK``). Electron Desktop without that env gate is
    never matched.
    """
    if client_entrypoint == "vscode":
        return True
    return client_entrypoint == "desktop" and _has_extension_key_fallback(environ)


def _parse_rollout_mode(value: object) -> OidcMigrationMode | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized == "forced":
        return "forced"
    if normalized == "soft":
        return "soft"
    return None


def _parse_vscode_rollout_mode(value: object) -> Literal["forced"] | None:
    if not isinstance(value, str):
        return None
    return "forced" if value.strip().lower() == "forced" else None


def vscode_oidc_migration_rollout_mode(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    variants: Mapping[str, object] | None = None,
    variants_from_cache: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Literal["off", "forced"]:
    """Resolve the VS Code OIDC forced-migration rollout mode (``"off" | "forced"``).

    Resolution precedence (highest first):
    1. Explicit non-empty ``VIBE_VSCODE_OIDC_MIGRATION_MODE`` env var:
       ``"forced"`` enables forced migration; ``"off"`` or any other non-empty
       value disables it (overriding GrowthBook).
    2. GrowthBook ``vibe_vscode_oidc_migration_mode`` variant when ``"forced"``
       AND evaluated live (``variants_from_cache=False``). A cached ``"forced"``
       variant is never honored so a kill-switch rollback takes effect
       immediately without lagging behind a stale disk cache.
    3. Default: ``"off"``. Completely isolated from CLI
       ``vibe_cli_oidc_migration*`` flags.
    """
    env = session_variables() if environ is None else environ
    mode_override = env.get(VSCODE_OIDC_MIGRATION_MODE_ENV_VAR)
    if mode_override is not None and mode_override.strip():
        return _parse_vscode_rollout_mode(mode_override) or "off"

    if variants is not None:
        resolved_variants: Mapping[str, object] | None = variants
        is_cached = variants_from_cache
    else:
        resolved_variants, is_cached = _growthbook_state_from_orchestrator(orchestrator)

    if resolved_variants and not is_cached:
        gb_mode = _parse_vscode_rollout_mode(
            resolved_variants.get(ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value)
        )
        if gb_mode is not None:
            return gb_mode

    return "off"


def oidc_migration_rollout_mode(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    variants: Mapping[str, object] | None = None,
    variants_from_cache: bool = False,
    environ: Mapping[str, str] | None = None,
) -> OidcMigrationRolloutMode:
    """Resolve the OIDC migration rollout mode (``"off" | "soft" | "forced"``).

    Resolution precedence (highest first):
    1. Explicit non-empty ``VIBE_CLI_OIDC_MIGRATION_MODE`` env var: ``"forced"``
       or ``"soft"`` selects that mode; ``"off"`` or any unrecognized non-empty
       value disables migration (overriding GrowthBook and legacy env flags).
    2. Explicit non-empty falsy ``VIBE_CLI_OIDC_MIGRATION_ENABLED`` env var
       (e.g. ``0`` / ``false``) disables migration (existing kill-switch).
    3. GrowthBook ``vibe_cli_oidc_migration_mode`` variant when ``"forced"`` or
       ``"soft"``; ``"forced"`` is honored only from a live GrowthBook eval and
       downgrades to ``"soft"`` when loaded from the on-disk eval cache so a
       kill-switch rollback never lags behind a stale cache. ``"off"``, absent,
       or unrecognized falls through so existing production
       ``vibe_cli_oidc_migration = true`` rules keep resolving to ``"soft"``.
    4. Legacy boolean rollout gate (``VIBE_CLI_OIDC_MIGRATION_ENABLED`` env var
       or GrowthBook ``vibe_cli_oidc_migration``): truthy resolves to ``"soft"``,
       otherwise ``"off"``.
    """
    env = session_variables() if environ is None else environ
    mode_override = env.get(OIDC_MIGRATION_MODE_ENV_VAR)
    if mode_override is not None and mode_override.strip():
        return _parse_rollout_mode(mode_override) or "off"

    legacy_override = env.get(OIDC_MIGRATION_ENV_VAR)
    if (
        legacy_override is not None
        and legacy_override.strip()
        and legacy_override.strip().lower() not in _TRUTHY_ENV_VALUES
    ):
        return "off"

    if variants is not None:
        resolved_variants: Mapping[str, object] | None = variants
        is_cached = variants_from_cache
    else:
        resolved_variants, is_cached = _growthbook_state_from_orchestrator(orchestrator)

    if resolved_variants:
        gb_mode = _parse_rollout_mode(
            resolved_variants.get(ExperimentName.OIDC_MIGRATION_MODE.value)
        )
        if gb_mode is not None:
            if gb_mode == "forced" and is_cached:
                return "soft"
            return gb_mode

    return (
        "soft"
        if _boolean_rollout_flag(
            env_var=OIDC_MIGRATION_ENV_VAR,
            experiment=ExperimentName.OIDC_MIGRATION,
            orchestrator=orchestrator,
            variants=resolved_variants,
            environ=env,
        )
        else "off"
    )


def _has_unoverridden_forced_variant(
    *, is_cli: bool, variants: Mapping[str, object], env: Mapping[str, str]
) -> bool:
    if is_cli:
        mode_override = env.get(OIDC_MIGRATION_MODE_ENV_VAR)
        if mode_override is not None and mode_override.strip():
            return False
        legacy_override = env.get(OIDC_MIGRATION_ENV_VAR)
        if (
            legacy_override is not None
            and legacy_override.strip()
            and legacy_override.strip().lower() not in _TRUTHY_ENV_VALUES
        ):
            return False
        return (
            _parse_rollout_mode(variants.get(ExperimentName.OIDC_MIGRATION_MODE.value))
            == "forced"
        )
    vscode_override = env.get(VSCODE_OIDC_MIGRATION_MODE_ENV_VAR)
    if vscode_override is not None and vscode_override.strip():
        return False
    return (
        _parse_vscode_rollout_mode(
            variants.get(ExperimentName.VSCODE_OIDC_MIGRATION_MODE.value)
        )
        == "forced"
    )


def should_confirm_live_forced_migration(
    *,
    client_entrypoint: str | None,
    variants: Mapping[str, object],
    whoami: WhoAmIResult | None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether an unmigrated CLI or VS Code session holding ``"forced"``
    variants should confirm a live GrowthBook eval before ``account/read``
    evaluates mode.

    Requires a cached ``whoami`` explicitly identifying a legacy ``"vibe"``
    API key so PAYG ``workspace``, ``codestral``, and other non-``vibe``
    keys never pay the live GrowthBook confirmation timeout at startup.
    """
    is_cli = client_entrypoint == "cli"
    is_vscode = not is_cli and is_vscode_migration_entrypoint(
        client_entrypoint, environ=environ
    )
    if (
        (not is_cli and not is_vscode)
        or whoami is None
        or not _is_explicit_vibe_api_key(whoami)
    ):
        return False
    env = session_variables() if environ is None else environ
    return (
        _has_unoverridden_forced_variant(is_cli=is_cli, variants=variants, env=env)
        and oidc_enabled()
        and not is_ci_env(env)
        and env_auth_mechanism_override(env) is not AuthMechanism.API_KEY
        and read_persisted_auth_mechanism() is not AuthMechanism.OIDC
    )


def oidc_migration_rollout_enabled(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    *,
    client_entrypoint: str | None = "cli",
    variants: Mapping[str, object] | None = None,
    variants_from_cache: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether any OIDC migration rollout mode is enabled for ``client_entrypoint``."""
    if client_entrypoint == "cli":
        return (
            oidc_migration_rollout_mode(
                orchestrator,
                variants=variants,
                variants_from_cache=variants_from_cache,
                environ=environ,
            )
            != "off"
        )
    if is_vscode_migration_entrypoint(client_entrypoint, environ=environ):
        return (
            vscode_oidc_migration_rollout_mode(
                orchestrator,
                variants=variants,
                variants_from_cache=variants_from_cache,
                environ=environ,
            )
            != "off"
        )
    return False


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
        oidc_config = OidcConfig.from_env()
        resolve_oidc_flow()
    except OidcError:
        return False
    return oidc_config.audience.rstrip("/") == DEFAULT_MISTRAL_SERVER_URL


def _has_persistent_token_store() -> bool:
    try:
        return configured_token_store() is not TokenStoreKind.MEMORY
    except TokenStoreError:
        return False


_PUBLIC_MISTRAL_API_BASES = frozenset({
    DEFAULT_MISTRAL_SERVER_URL.rstrip("/"),
    DEFAULT_MISTRAL_API_BASE.rstrip("/"),
})


def _is_public_mistral_api_base(api_base: str) -> bool:
    return api_base.strip().rstrip("/").lower() in _PUBLIC_MISTRAL_API_BASES


def _has_other_provider_reusing_mistral_api_key(
    config: VibeConfigSchema, provider: ProviderConfig
) -> bool:
    return any(
        other is not provider
        and other.name != provider.name
        and other.api_key_env_var == DEFAULT_MISTRAL_API_ENV_KEY
        and (
            not other.uses_mistral_connection
            or not _is_public_mistral_api_base(other.api_base)
        )
        for other in config.providers
    )


def _passes_sync_eligibility(
    *,
    is_vscode: bool,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    whoami: WhoAmIResult | None,
    auth_mechanism: AuthMechanism | None,
    rollout_mode: OidcMigrationRolloutMode,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    if rollout_mode == "off" or whoami is None:
        return False
    key_eligible = (
        _is_explicit_vibe_api_key(whoami)
        if is_vscode
        else _is_eligible_api_key(
            whoami,
            include_payg=oidc_migration_include_payg_enabled(
                orchestrator, variants=growthbook_variants, environ=environ
            ),
        )
    )
    return (
        oidc_enabled()
        and not is_ci_env(environ)
        and env_auth_mechanism_override(environ) is not AuthMechanism.API_KEY
        and auth_mechanism is AuthMechanism.API_KEY
        and read_persisted_auth_mechanism() is not AuthMechanism.OIDC
        and key_eligible
        and (whoami.organization_kind or "").strip().upper() != "P"
        and _is_public_mistral_saas_provider(
            config, provider, whoami, pinned_console_url=pinned_console_url_from_env()
        )
        and not _has_other_provider_reusing_mistral_api_key(config, provider)
        and _has_valid_public_oidc_config()
        and _has_persistent_token_store()
    )


async def evaluate_oidc_migration_mode(
    *,
    client_entrypoint: str | None,
    config: VibeConfigSchema,
    provider: ProviderConfig,
    whoami: WhoAmIResult | None,
    auth_mechanism: AuthMechanism | None,
    credential_source: ProviderCredentialSourceKind | None = None,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    growthbook_variants: Mapping[str, object] | None = None,
    growthbook_variants_from_cache: bool = False,
    environ: Mapping[str, str] | None = None,
) -> OidcMigrationMode | None:
    """Return ``"forced"``, ``"soft"``, or ``None`` for this user's OIDC migration.

    CLI connections evaluate against ``vibe_cli_oidc_migration_mode`` /
    ``vibe_cli_oidc_migration``. Forced mode activates only when the resolved
    rollout mode is ``"forced"`` AND ``whoami`` explicitly identifies a legacy
    Vibe API key (``is_vibe_api_key is True``, or ``api_key_scope == "vibe"``
    when ``is_vibe_api_key`` is absent — never ``is_vibe_api_key is False``,
    never ``workspace`` PAYG keys even when
    ``vibe_cli_oidc_migration_include_payg`` is enabled, and never when both
    ``is_vibe_api_key`` and ``api_key_scope`` are ``None`` on older/MAIS
    backends). Other eligible CLI keys under a ``"forced"`` rollout downgrade
    safely to ``"soft"``.

    VS Code connections (``entrypoint == "vscode"`` or transitional
    ``"desktop"`` + ``VIBE_EXTENSION_KEY_FALLBACK``) evaluate strictly against
    ``vibe_vscode_oidc_migration_mode`` (live-eval only) and reuse all CLI
    safety gates, returning ``"forced"`` only for explicit legacy Vibe API keys
    (never PAYG, never soft downgrade, never cached ``"forced"``).
    """
    is_cli = client_entrypoint == "cli"
    is_vscode = not is_cli and is_vscode_migration_entrypoint(
        client_entrypoint, environ=environ
    )
    if not is_cli and not is_vscode:
        return None
    rollout_mode: OidcMigrationRolloutMode = (
        oidc_migration_rollout_mode(
            orchestrator,
            variants=growthbook_variants,
            variants_from_cache=growthbook_variants_from_cache,
            environ=environ,
        )
        if is_cli
        else vscode_oidc_migration_rollout_mode(
            orchestrator,
            variants=growthbook_variants,
            variants_from_cache=growthbook_variants_from_cache,
            environ=environ,
        )
    )
    if not _passes_sync_eligibility(
        is_vscode=is_vscode,
        config=config,
        provider=provider,
        whoami=whoami,
        auth_mechanism=auth_mechanism,
        rollout_mode=rollout_mode,
        orchestrator=orchestrator,
        growthbook_variants=growthbook_variants,
        environ=environ,
    ):
        return None
    source = credential_source
    if source is None:
        from vibe.app_server._provider_auth import active_credential_source

        source = await active_credential_source(provider, uses_cli_oidc=False)
    if source not in _ELIGIBLE_API_KEY_SOURCES:
        return None
    if (
        rollout_mode == "forced"
        and whoami is not None
        and _is_explicit_vibe_api_key(whoami)
    ):
        return "forced"
    return None if is_vscode else "soft"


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
    growthbook_variants_from_cache: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff this CLI user should be offered OIDC migration (soft or forced)."""
    return (
        await evaluate_oidc_migration_mode(
            client_entrypoint=client_entrypoint,
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=auth_mechanism,
            credential_source=credential_source,
            orchestrator=orchestrator,
            growthbook_variants=growthbook_variants,
            growthbook_variants_from_cache=growthbook_variants_from_cache,
            environ=environ,
        )
        is not None
    )


__all__ = [
    "OIDC_MIGRATION_ENV_VAR",
    "OIDC_MIGRATION_INCLUDE_PAYG_ENV_VAR",
    "OIDC_MIGRATION_MODE_ENV_VAR",
    "VSCODE_EXTENSION_KEY_FALLBACK_ENV_VAR",
    "VSCODE_OIDC_MIGRATION_MODE_ENV_VAR",
    "OidcMigrationEligibility",
    "OidcMigrationMode",
    "OidcMigrationRolloutMode",
    "evaluate_oidc_migration_eligibility",
    "evaluate_oidc_migration_mode",
    "is_ci_env",
    "is_vscode_migration_entrypoint",
    "oidc_migration_include_payg_enabled",
    "oidc_migration_rollout_enabled",
    "oidc_migration_rollout_mode",
    "should_confirm_live_forced_migration",
    "vscode_oidc_migration_rollout_mode",
]
