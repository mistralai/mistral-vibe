from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from vibe.app_server._config_paths import ACTIVE_MODEL_PATH, model_thinking_path
from vibe.app_server._config_write import config_write_ops_to_patches
from vibe.app_server.protocol import ConfigWriteOpWire
from vibe.core.config.layer import ConfigLayerError, RawConfig
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator, ConfigPatchValidationError
from vibe.core.config.patch import AddOperationPatch, RemoveOperationPatch
from vibe.core.config.vibe_schema import VibeConfigSchema


def active_model_override_write_requested(ops: Sequence[ConfigWriteOpWire]) -> bool:
    return any(
        op.path == ACTIVE_MODEL_PATH and op.target_layer in {None, OverridesLayer.NAME}
        for op in ops
    )


def with_session_active_model_write(
    ops: Sequence[ConfigWriteOpWire],
) -> list[ConfigWriteOpWire]:
    """Mirror implicit active-model writes into the session override layer."""
    mirrored = list(ops)
    mirrored.extend(
        op.model_copy(update={"target_layer": OverridesLayer.NAME})
        for op in ops
        if op.path == ACTIVE_MODEL_PATH and op.target_layer is None
    )
    return mirrored


def override_active_model(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> str | None:
    layer = next(
        (layer for layer in orchestrator.layers if layer.name == OverridesLayer.NAME),
        None,
    )
    if layer is None:
        return None
    data = layer.cached_data
    if data is None:
        return None
    active_model = getattr(data, "active_model", None)
    return active_model if isinstance(active_model, str) else None


def active_model_is_pinned(orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> bool:
    return bool(
        orchestrator.config.active_model
        and (
            orchestrator.persisted_active_model() or override_active_model(orchestrator)
        )
    )


async def set_session_active_model_override(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    active_model: str,
    *,
    reason: str,
    preflight: Callable[[VibeConfigSchema], Awaitable[None]] | None = None,
) -> list[BaseException]:
    if override_active_model(orchestrator) == active_model:
        return []
    return await orchestrator.apply_patch(
        [
            AddOperationPatch(
                path=ACTIVE_MODEL_PATH,
                value=active_model,
                target_layer_name=OverridesLayer.NAME,
            )
        ],
        reason=reason,
        preflight=preflight,
    )


async def clear_session_active_model_override(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], *, reason: str
) -> list[BaseException]:
    if override_active_model(orchestrator) is None:
        return []
    return await orchestrator.apply_patch(
        [
            RemoveOperationPatch(
                path=ACTIVE_MODEL_PATH, target_layer_name=OverridesLayer.NAME
            )
        ],
        reason=reason,
    )


def _sets_thinking(
    config: VibeConfigSchema, data: RawConfig | None, alias: str
) -> bool:
    if data is None:
        return False
    entry = config.layer_models(data.model_dump()).get(alias)
    return isinstance(entry, Mapping) and isinstance(entry.get("thinking"), str)


# These outrank the session override, so a level they set for a model is the one
# that model runs whatever the session says.
_LAYERS_OUTRANKING_THE_SESSION = frozenset({
    AgentProfileLayer.NAME,
    AdminConfigLayer.NAME,
})


# The layers a model's default level comes from: what it runs on when nobody
# chose a level for it.
_DEFAULT_LEVEL_LAYERS = frozenset({
    DefaultConfigLayer.NAME,
    ModelCatalogLayer.NAME,
    GrowthbookLayer.NAME,
})


async def model_default_thinking(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], alias: str
) -> str | None:
    """The level this model runs on when no one chose one: the catalog
    filter's when it sets one, else the catalog's or the built-in one, else
    the default of the levels the model lists.

    None when none of those gives a level, as for a model with the default
    five levels that only the user's own config defines, or when the layers
    cannot be read on their own.
    """
    without = [
        layer.name
        for layer in orchestrator.layers
        if layer.name not in _DEFAULT_LEVEL_LAYERS
    ]
    try:
        config = await orchestrator.preview_patch([], without=without)
    except (ConfigLayerError, ConfigPatchValidationError, ValueError):
        return None
    model = config.models.get(alias)
    if model is not None and model.thinking_is_set:
        return model.thinking
    # Read from the merged config: the levels may come from any layer, the
    # admin config's included, and the route starts on their default.
    merged = orchestrator.config.models.get(alias)
    return merged.levels_default if merged is not None else None


def model_thinking_is_session_writable(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], alias: str
) -> bool:
    """Whether a level scoped to the session would be the one this model runs.

    Declaring the model is not claiming its level: a profile that pins one
    without saying how hard it thinks leaves that to whoever is using it.
    """
    return not any(
        layer.name in _LAYERS_OUTRANKING_THE_SESSION
        and _sets_thinking(orchestrator.config, layer.cached_data, alias)
        for layer in orchestrator.layers
    )


async def set_session_reasoning_effort_override(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    reasoning_effort: str,
    *,
    reason: str,
) -> list[BaseException]:
    """Scope the active model's level to the session.

    Through the same translation a ``config/write`` uses: a model that no
    durable layer declares is materialized with its identity fields, except
    one the catalog layer defines, which keeps a settings-only entry.
    """
    alias = orchestrator.config.get_active_model().alias
    if not model_thinking_is_session_writable(orchestrator, alias):
        return []
    ops = [
        ConfigWriteOpWire(
            op="set",
            path=model_thinking_path(alias),
            value=reasoning_effort,
            target_layer=OverridesLayer.NAME,
        )
    ]
    operations = config_write_ops_to_patches(
        orchestrator.config,
        ops,
        sparse_override_model_aliases=await orchestrator.sparse_override_model_aliases(),
    )
    return await orchestrator.apply_patch(operations, reason=reason)
