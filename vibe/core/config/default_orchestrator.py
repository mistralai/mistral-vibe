from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from vibe.core.config._external_monitoring import (
    ExternalMonitoringPolicyLayer,
    is_external_monitoring_disabled,
)
from vibe.core.config._migration import migrate_config_layers
from vibe.core.config.harness_files import (
    HarnessFilesManager,
    get_harness_files_manager,
)
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.utils.http import configure_ssl_context
from vibe.utils.session_environment import current_session_environment, fallback_cwd


async def build_default_orchestrator(
    data: dict[str, Any] | None = None,
    *,
    harness_files: HarnessFilesManager | None = None,
) -> ConfigOrchestrator[VibeConfigSchema]:
    """Build the CLI ConfigOrchestrator with the standard layer stack.

    Priority order (lowest to highest): schema defaults, the model catalog,
    GrowthBook experiments, read-only user config fragments
    (``config.d/*.toml``), user TOML, project TOML, VIBE_* env vars, runtime
    overrides, agent profile overrides, enforced admin config. The agent-profile
    slot ships empty and is
    filled in place by AgentManager; the admin layer stays on top so an enforced
    org config shadows every layer below it. Both the user and project TOML
    layers are installed together when
    their sources are enabled, so a trusted project config inherits unspecified
    values from the user config and both TOML layers override GrowthBook
    assignments. The default persistence target is the user layer, otherwise a
    trusted project layer, otherwise an ephemeral fallback. When the harness
    files carry a ``user_config``, it stands in for the user TOML, and saves to
    it stay in memory.
    """
    manager = harness_files or get_harness_files_manager()
    user_layer = _user_layer(manager) if "user" in manager.sources else None
    # A supplied user config stands in for the whole on-disk user config, so
    # disk fragments ride along only with the file-backed user layer.
    fragments_layer = (
        UserConfigFragmentsLayer(
            path=manager.user_config_fragments_dir, schema=VibeConfigSchema
        )
        if isinstance(user_layer, UserConfigLayer)
        else None
    )
    project_layer = project_config_layer(manager)
    override_layer = OverridesLayer(data=data or {})

    def default_layer_resolver() -> ConfigLayer[RawConfig]:
        # User config wins by default: a project config discovered by walking up
        # parents is rarely the scope the user meant in a monorepo.
        if user_layer is not None:
            return user_layer
        if project_layer is not None and project_layer.is_trusted:
            return project_layer
        return override_layer

    layers = [
        DefaultConfigLayer(schema=VibeConfigSchema),
        # Filled at runtime from the cached or fetched model catalog.
        ModelCatalogLayer(),
        GrowthbookLayer(),
        # Read-only split-out user config; config.toml above it refines it.
        *([fragments_layer] if fragments_layer is not None else []),
        *([user_layer] if user_layer is not None else []),
        *([project_layer] if project_layer is not None else []),
        # A client's own ``VIBE_*`` variables on a shared server, except the
        # process-wide ones (TLS, log level); else the process's.
        EnvironmentLayer(schema=VibeConfigSchema, environ=_session_variables()),
        override_layer,
        # Empty slot filled in place by AgentManager when a profile is selected
        AgentProfileLayer(),
        # Enforced MDM-deployed local managed config file (read-only).
        LocalManagedConfigLayer(),
        # Highest priority: org-enforced cloud config populated at runtime.
        AdminConfigLayer(),
        *(
            [ExternalMonitoringPolicyLayer()]
            if is_external_monitoring_disabled()
            else []
        ),
    ]

    await migrate_config_layers(layers)

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=layers,
        default_layer_resolver=default_layer_resolver,
    )
    await asyncio.to_thread(
        configure_ssl_context,
        enable_system_trust_store=orchestrator.config.enable_system_trust_store,
        client_certificate=orchestrator.config.tls_client_certificate(),
    )
    return orchestrator


def _session_variables() -> Mapping[str, str] | None:
    environment = current_session_environment()
    return None if environment is None else environment.settings_variables()


def project_config_layer(manager: HarnessFilesManager) -> ProjectConfigLayer | None:
    """The project TOML layer a session opened with *manager* reads, if any."""
    if not manager.project_source_enabled:
        return None
    return ProjectConfigLayer(
        path=manager.cwd or fallback_cwd(), trust_store=manager.trust_store
    )


async def with_project_layer(
    base: ConfigOrchestrator[VibeConfigSchema], harness_files: HarnessFilesManager
) -> ConfigOrchestrator[VibeConfigSchema]:
    """A copy of *base*, built without a project, with the project layer a
    session opened with *harness_files* reads, where that session has it.

    Saves building the shared layers (catalog, GrowthBook, user, admin) again
    for each project. The layer goes just above the user's TOML, below the
    environment, overrides and admin, as in ``build_default_orchestrator``.
    """
    orchestrator = base.copy()
    project_layer = project_config_layer(harness_files)
    if project_layer is None:
        return orchestrator
    names = [layer.name for layer in orchestrator.layers]
    if ProjectConfigLayer.NAME in names:
        raise ValueError("The base config already has a project layer")
    below = (EnvironmentLayer.NAME, OverridesLayer.NAME)
    index = next((i for i, name in enumerate(names) if name in below), len(names))
    # With the base's file layers in view, as a session migrates them: a
    # migration decides what to leave alone from what every file defines.
    await migrate_config_layers([*orchestrator.layers, project_layer])
    orchestrator.insert_layer(project_layer, index)
    await orchestrator.arebuild()
    return orchestrator


def _user_layer(manager: HarnessFilesManager) -> ConfigLayer[RawConfig]:
    if manager.user_config is None:
        return UserConfigLayer(path=manager.user_config_file)
    return SuppliedUserConfigLayer(data=manager.user_config)


async def build_user_config_orchestrator() -> ConfigOrchestrator[VibeConfigSchema]:
    """Build a user-config orchestrator that still honors org-enforced config.

    Includes the admin layer so managed-config flags like ``enable_mcp`` are
    visible to sessionless CLI commands (``vibe mcp add`` / ``vibe mcp remove``).
    The layer starts empty; callers must load the org config into it
    (``apply_held_admin_config``) before relying on the enforced values.
    """
    manager = get_harness_files_manager()
    user_layer = UserConfigLayer(path=manager.user_config_file)
    # Defaults and fragments ride along so a sparse entry refining a built-in
    # or fragment model validates as in the full stack; writes keep targeting
    # config.toml.
    layers: list[ConfigLayer[RawConfig]] = [
        DefaultConfigLayer(schema=VibeConfigSchema),
        UserConfigFragmentsLayer(
            path=manager.user_config_fragments_dir, schema=VibeConfigSchema
        ),
        user_layer,
    ]
    # User-scope view: a project-defined ``local`` is invisible here, so a
    # sparse user entry may still get stamped. Harmless — a higher complete
    # entry wins the merge — and the full stack migrates with cross-file
    # visibility at startup.
    managed_layer = LocalManagedConfigLayer()
    admin_layer = AdminConfigLayer()
    await migrate_config_layers(layers)
    all_layers: list[ConfigLayer[RawConfig]] = [*layers, managed_layer, admin_layer]
    if is_external_monitoring_disabled():
        all_layers.append(ExternalMonitoringPolicyLayer())
    return await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=all_layers,
        default_layer_resolver=lambda: user_layer,
    )
