from __future__ import annotations

from enum import StrEnum
from typing import Final

from vibe.observability.logging import logger


class ExperimentSurface(StrEnum):
    LEGACY = "legacy"
    UNIFIED = "unified"


class ExperimentName(StrEnum):
    SYSTEM_PROMPT = "vibe_cli_system_prompt"
    # The behavior part of the system prompt, so a new one ships without a
    # release. A non-blank value takes precedence over the SYSTEM_PROMPT
    # variant's; the app server still appends the client surface block.
    SYSTEM_PROMPT_BEHAVIOR = "vibe_cli_system_prompt_behavior"
    # Per-model system prompt snippets appended at the end of the behavior
    # section (before the client surface block). JSON map of model identifier
    # (alias, model name, or catalog alias) -> prompt text; empty by default.
    MODEL_SYSTEM_PROMPTS = "vibe_cli_model_system_prompts"
    MANAGED_SHELL_TOOLS = "vibe_cli_managed_shell_tools"
    SMART_APPROVE = "vibe_cli_smart_approve"
    SMART_APPROVE_APP_SERVER = "vibe_cli_smart_approve_app_server"
    DEFAULT_AGENT = "vibe_cli_default_agent"
    REGISTRY_SKILLS = "vibe_cli_registry_skills"
    MISTRAL_MCP_CONNECTOR = "vibe_cli_mistral_mcp_connector"
    MODEL_CATALOG_FILTER = "vibe_cli_model_catalog_filter"
    STORAGE_USAGE = "vibe_storage_usage"
    PR_AUTO_FIX = "vibe_pr_auto_fix"
    PR_AUTO_FIX_NEW_PRS = "vibe_pr_auto_fix_new_prs"
    TARGET_RUNTIME = "vibe_cli_target_runtime_migration"
    OIDC_MIGRATION = "vibe_cli_oidc_migration"
    OIDC_MIGRATION_INCLUDE_PAYG = "vibe_cli_oidc_migration_include_payg"
    OIDC_MIGRATION_MODE = "vibe_cli_oidc_migration_mode"
    VSCODE_OIDC_MIGRATION_MODE = "vibe_vscode_oidc_migration_mode"
    OIDC_RECOVERY = "vibe_cli_oidc_recovery"
    FINAL_MESSAGE_GUIDANCE = "vibe_cli_final_message_guidance"
    MINIMAL_HARNESS_PROMPT = "vibe_cli_minimal_harness_prompt"
    WAKE_ON_PROCESS_END = "vibe_cli_wake_on_process_end"
    # Turns on experimental_shared_app_server below the user's config: the CLI
    # caches it and applies it from its next launch (ADR 0023).
    SHARED_APP_SERVER = "vibe_cli_shared_app_server"
    SANDBOX = "vibe_cli_sandbox"


DEFAULT_VARIANTS: Final[dict[ExperimentName, object]] = {
    ExperimentName.SYSTEM_PROMPT: "cli",
    ExperimentName.SYSTEM_PROMPT_BEHAVIOR: "",
    ExperimentName.MODEL_SYSTEM_PROMPTS: {},
    ExperimentName.MANAGED_SHELL_TOOLS: "legacy",
    ExperimentName.SMART_APPROVE: False,
    ExperimentName.SMART_APPROVE_APP_SERVER: False,
    ExperimentName.DEFAULT_AGENT: "",
    ExperimentName.REGISTRY_SKILLS: False,
    ExperimentName.MISTRAL_MCP_CONNECTOR: False,
    ExperimentName.MODEL_CATALOG_FILTER: {},
    ExperimentName.STORAGE_USAGE: False,
    ExperimentName.PR_AUTO_FIX: False,
    ExperimentName.PR_AUTO_FIX_NEW_PRS: False,
    ExperimentName.TARGET_RUNTIME: False,
    ExperimentName.OIDC_MIGRATION: False,
    ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG: False,
    ExperimentName.OIDC_MIGRATION_MODE: "off",
    ExperimentName.VSCODE_OIDC_MIGRATION_MODE: "off",
    ExperimentName.OIDC_RECOVERY: False,
    ExperimentName.FINAL_MESSAGE_GUIDANCE: False,
    ExperimentName.MINIMAL_HARNESS_PROMPT: False,
    ExperimentName.WAKE_ON_PROCESS_END: False,
    ExperimentName.SHARED_APP_SERVER: False,
    ExperimentName.SANDBOX: False,
}

assert all(name in DEFAULT_VARIANTS for name in ExperimentName), (
    "Every ExperimentName must have a default in DEFAULT_VARIANTS"
)


# Declared, not inferred from config-field reachability: a wrong inference fails
# silently in the direction that corrupts the readout.
EXPERIMENT_SURFACES: Final[dict[ExperimentName, frozenset[ExperimentSurface]]] = {
    ExperimentName.SYSTEM_PROMPT: frozenset(ExperimentSurface),
    # Only the Unified runtime composes the system prompt from this text.
    ExperimentName.SYSTEM_PROMPT_BEHAVIOR: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.MODEL_SYSTEM_PROMPTS: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.REGISTRY_SKILLS: frozenset(ExperimentSurface),
    # ``managed_shell_tools_enabled`` is read only by the legacy ToolManager; the
    # Harness owns the tool surface, so the variant can never apply on Unified.
    ExperimentName.MANAGED_SHELL_TOOLS: frozenset({ExperimentSurface.LEGACY}),
    # Smart approve's ``classify`` tool-gate lives in the Unified Harness runtime;
    # the legacy backend has no classifier gate, so the variant only applies there.
    ExperimentName.SMART_APPROVE: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.SMART_APPROVE_APP_SERVER: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.DEFAULT_AGENT: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.MISTRAL_MCP_CONNECTOR: frozenset(ExperimentSurface),
    ExperimentName.MODEL_CATALOG_FILTER: frozenset(ExperimentSurface),
    ExperimentName.STORAGE_USAGE: frozenset(ExperimentSurface),
    # Auto-fix runs in the Unified app server's Desktop sessions only.
    ExperimentName.PR_AUTO_FIX: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.PR_AUTO_FIX_NEW_PRS: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Unified backend's app server chooses a Session's runtime.
    ExperimentName.TARGET_RUNTIME: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.OIDC_MIGRATION: frozenset(ExperimentSurface),
    ExperimentName.OIDC_MIGRATION_INCLUDE_PAYG: frozenset(ExperimentSurface),
    ExperimentName.OIDC_MIGRATION_MODE: frozenset(ExperimentSurface),
    # Only the Unified app server evaluates VS Code OIDC forced migration eligibility.
    ExperimentName.VSCODE_OIDC_MIGRATION_MODE: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Unified app server evaluates 401 -> OIDC recovery eligibility.
    ExperimentName.OIDC_RECOVERY: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Unified app server appends the client surface block.
    ExperimentName.FINAL_MESSAGE_GUIDANCE: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Unified app server composes harness guidance, surface instructions,
    # and packaged built-in plugins.
    ExperimentName.MINIMAL_HARNESS_PROMPT: frozenset({ExperimentSurface.UNIFIED}),
    ExperimentName.WAKE_ON_PROCESS_END: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Rust CLI, served by the Unified app server, reads it.
    ExperimentName.SHARED_APP_SERVER: frozenset({ExperimentSurface.UNIFIED}),
    # Only the Unified app server runs shell commands in the OS sandbox.
    ExperimentName.SANDBOX: frozenset({ExperimentSurface.UNIFIED}),
}

assert all(name in EXPERIMENT_SURFACES for name in ExperimentName), (
    "Every ExperimentName must declare its surfaces in EXPERIMENT_SURFACES"
)


def is_exposure_eligible(name: ExperimentName, surface: ExperimentSurface) -> bool:
    # An inert variant still resolves and still caches; only the exposure is
    # suppressed, because reporting one claims a treatment never served.
    if surface in EXPERIMENT_SURFACES[name]:
        return True
    logger.debug(
        "Suppressing %s exposure: no consumer on the %s surface",
        name.value,
        surface.value,
    )
    return False
