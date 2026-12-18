"""The `/config` settings screen's `config/fields/read` answer."""

from __future__ import annotations

from vibe.app_server._config_groups import group_wires
from vibe.app_server._config_introspect import (
    HIDDEN_SETTINGS,
    POPULAR_SETTINGS,
    build_field_wires,
    collect_layer_values,
    locking_layers,
    shadowing_layer,
)
from vibe.app_server._config_write import config_write_targets
from vibe.app_server.protocol import ConfigFieldsReadResponse, ConfigFieldWire
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.patch import escape_json_pointer_token
from vibe.core.config.vibe_schema import VibeConfigSchema


async def config_fields_response(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> ConfigFieldsReadResponse:
    layer_values = await collect_layer_values(orchestrator.layers, orchestrator.config)
    # Per-tool config editing is not exposed in the settings screen yet.
    targets = config_write_targets(orchestrator)
    fields = [
        wire.model_copy(
            update={"shadowed_by": _shadowed_by(orchestrator, wire, targets)}
        )
        for wire in build_field_wires(
            orchestrator.config,
            layer_values,
            popular=POPULAR_SETTINGS,
            locking_layers=locking_layers(orchestrator),
        )
        if wire.name not in HIDDEN_SETTINGS
    ]
    return ConfigFieldsReadResponse(
        fields=fields, targets=targets, groups=group_wires()
    )


def _shadowed_by(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    wire: ConfigFieldWire,
    targets: list[str],
) -> dict[str, str]:
    # A model-scoped row writes a nested path, whose origin may be a sibling's.
    if wire.path != f"/{escape_json_pointer_token(wire.name)}":
        return {}
    return {
        target: origin
        for target in targets
        if (origin := shadowing_layer(orchestrator, wire.name, target)) is not None
    }
