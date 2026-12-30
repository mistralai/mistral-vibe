from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import enum
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin
from urllib.parse import urlsplit, urlunsplit

from pydantic.fields import FieldInfo
from pydantic_core import to_jsonable_python

from vibe.app_server._config_groups import group_of, label_of
from vibe.app_server.protocol import (
    ConfigEffectiveReadResponse,
    ConfigFieldKind,
    ConfigFieldWire,
    ConfigLayerValueWire,
    ConfigShadowedWrite,
    PrAutomationDefaultsView,
    PrAutomationSettingView,
    TelemetrySettingView,
)
from vibe.core.config._catalog_filter import CATALOG_FILTER_KEY, with_remote_models
from vibe.core.config._external_monitoring import ExternalMonitoringPolicyLayer
from vibe.core.config._telemetry_off_only import (
    OFF_ONLY_LAYERS,
    TELEMETRY_KEY,
    without_telemetry_opt_ins,
)
from vibe.core.config._user_config_only import (
    is_key_dropped_in_layer,
    without_user_config_only_keys_elsewhere,
)
from vibe.core.config.layer import ConfigLayer, ConfigLayerError, RawConfig
from vibe.core.config.layers.admin import ENFORCED_LAYERS
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.patch import (
    escape_json_pointer_token,
    unescape_json_pointer_token,
)
from vibe.core.config.schema import MergeFieldMetadata
from vibe.core.config.vibe_schema import VibeConfigSchema, hidden_config_keys
from vibe.core.utils.merge import MergeStrategy

DEFAULT_ORIGIN = "default"
AUTO_COMPACT_THRESHOLD = "auto_compact_threshold"
MAX_CONTEXT_LENGTH = "max_context_length"
TELEMETRY_FIELD = "enable_telemetry"
_REDACTED = "<redacted>"
# Config entries whose values are credentials as often as not: header and
# environment mappings, the command line of a local MCP server, and the
# passphrase of the TLS client key.
CLIENT_KEY_PASSPHRASE = "client_key_passphrase"
_SECRET_KEYS = frozenset({
    "headers",
    "extra_headers",
    "env",
    "args",
    CLIENT_KEY_PASSPHRASE,
})
# Only an MCP server's command is redacted: tool configs may have their own.
_MCP_SERVERS_KEY = "mcp_servers"
_MCP_COMMAND_KEY = "command"
# A provider's credential helper, redacted like an MCP server's command.
_CREDENTIAL_COMMAND_KEY = "credential_command"

# Fields never rendered in the settings UI: those a runtime layer populates,
# tools, a secret the UI would show in clear, and the migration bookkeeping
# Vibe writes itself. Flag-gated ones are in hidden_config_keys.
HIDDEN_SETTINGS: frozenset[str] = VibeConfigSchema.RUNTIME_INJECTED_FIELDS | {
    "tools",
    "applied_migrations",
    CLIENT_KEY_PASSPHRASE,
}

POPULAR_SETTINGS: frozenset[str] = frozenset({
    "active_model",
    "theme",
    "default_agent",
    "mcp_servers",
    "auto_compact_threshold",
    "bypass_tool_permissions",
    "autocopy_to_clipboard",
    "ask_confirmation_on_exit",
    "enable_notifications",
    "voice_mode_enabled",
    "enable_telemetry",
})


def locking_layers(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], target: str | None = None
) -> frozenset[str]:
    """The layers that outrank ``target`` and cannot be written through the
    config API: the environment and the org's admin config. A value one of them
    sets is locked: writing it to ``target`` changes nothing.

    ``target`` defaults to the layer an implicit write goes to. The session's
    own override and the agent profile may also sit above it, but they are the
    session's choices, not a setting the user cannot change.
    """
    names = [layer.name for layer in orchestrator.layers]
    target = target or orchestrator.writable_layer_name
    if target not in names:
        return frozenset()
    above = names[names.index(target) + 1 :]
    return frozenset(name for name in above if name in _UNWRITABLE_LAYERS)


_UNWRITABLE_LAYERS = frozenset({
    EnvironmentLayer.NAME,
    *ENFORCED_LAYERS,
    ExternalMonitoringPolicyLayer.NAME,
})


def field_origin(config: VibeConfigSchema, name: str) -> str:
    """The layer a top-level field's value comes from."""
    return config.origin_of(name) or DEFAULT_ORIGIN


def telemetry_setting_view(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> TelemetrySettingView:
    config = orchestrator.config
    origin = field_origin(config, TELEMETRY_FIELD)
    return TelemetrySettingView(
        enabled=config.enable_telemetry,
        origin=origin,
        locked=origin in locking_layers(orchestrator),
    )


PR_AUTO_FIX_DEFAULT_FIELD = "pr_auto_fix_new_prs"
PR_AUTO_MERGE_DEFAULT_FIELD = "pr_auto_merge_new_prs"
PR_ARCHIVE_DEFAULT_FIELD = "pr_archive_on_merge_new_prs"


def pr_automation_defaults_view(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> PrAutomationDefaultsView:
    config = orchestrator.config
    locking = locking_layers(orchestrator)

    def setting(name: str) -> PrAutomationSettingView:
        origin = field_origin(config, name)
        return PrAutomationSettingView(
            enabled=getattr(config, name), origin=origin, locked=origin in locking
        )

    return PrAutomationDefaultsView(
        available=config.enable_pr_monitoring
        and config.experimental_enable_pr_auto_fix,
        auto_fix=setting(PR_AUTO_FIX_DEFAULT_FIELD),
        auto_merge=setting(PR_AUTO_MERGE_DEFAULT_FIELD),
        archive_on_merge=setting(PR_ARCHIVE_DEFAULT_FIELD),
    )


def shadowed_writes(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    writes: Iterable[tuple[str, str | None]],
) -> list[ConfigShadowedWrite]:
    """The written top-level fields whose value another layer still decides,
    from ``(path, target layer)`` pairs: any higher layer but the session's own
    choices, or a lower one when the merge drops the target's value (see
    ``shadowing_layer``).

    Only a whole top-level field is checked: ``origin_of`` names the last layer
    that touched a field, which for a nested path may be a sibling's.
    """
    shadowed: dict[str, ConfigShadowedWrite] = {}
    for path, target in writes:
        match path.split("/"):
            case ["", token]:
                name = unescape_json_pointer_token(token)
            case _:
                continue
        origin = shadowing_layer(orchestrator, name, target)
        if origin is not None:
            shadowed.setdefault(path, ConfigShadowedWrite(path=path, origin=origin))
    return list(shadowed.values())


# The session's own choices: a value they hold is not one the user cannot change.
_SESSION_CHOICE_LAYERS = frozenset({OverridesLayer.NAME, AgentProfileLayer.NAME})


def shadowing_layer(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], name: str, target: str | None
) -> str | None:
    """The layer that keeps a top-level field's value when ``target`` holds a
    write of it, or None when the write takes effect.

    A layer above the target decides, unless the field merges its layers or
    that layer is the session's own choice; the merge also drops some values
    from some layers: a project's telemetry opt-in, a restricted key (the
    shared app server, the sandbox flag, the target runtime flag) in a layer
    not allowed to set it.
    """
    names = [layer.name for layer in orchestrator.layers]
    target = target or orchestrator.writable_layer_name
    info = VibeConfigSchema.model_fields.get(name)
    if target not in names or info is None or _merges(info):
        return None
    config = orchestrator.config
    origin = field_origin(config, name)
    if origin == target:
        return None
    if is_key_dropped_in_layer(name, target):
        return origin
    if target in OFF_ONLY_LAYERS and (
        (name == TELEMETRY_KEY and not config.enable_telemetry)
        or (name == "enable_auto_approve" and not config.enable_auto_approve)
    ):
        return origin
    rank = names.index(origin) if origin in names else -1
    if rank > names.index(target) and origin not in _SESSION_CHOICE_LAYERS:
        return origin
    return None


_SCALAR_KINDS: tuple[tuple[type, ConfigFieldKind], ...] = (
    (bool, ConfigFieldKind.BOOL),
    (int, ConfigFieldKind.INT),
    (float, ConfigFieldKind.FLOAT),
    (str, ConfigFieldKind.STR),
)


def classify_annotation(annotation: Any) -> tuple[ConfigFieldKind, tuple[str, ...]]:
    """Map a field annotation to its editor kind and any enum choices."""
    if get_origin(annotation) in {Union, UnionType}:
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(non_none) == 1:
            annotation = non_none[0]
    if get_origin(annotation) is list:
        args = get_args(annotation)
        item = args[0] if args else None
        if isinstance(item, type) and issubclass(
            item, (str, int, float, bool, Path, enum.Enum)
        ):
            return ConfigFieldKind.LIST, ()
        return ConfigFieldKind.COMPLEX, ()
    if not isinstance(annotation, type):
        return ConfigFieldKind.COMPLEX, ()
    if issubclass(annotation, enum.Enum):
        return ConfigFieldKind.ENUM, tuple(str(member.value) for member in annotation)
    return next(
        (
            (kind, ())
            for scalar_type, kind in _SCALAR_KINDS
            if issubclass(annotation, scalar_type)
        ),
        (ConfigFieldKind.COMPLEX, ()),
    )


async def collect_layer_values(
    layers: Sequence[ConfigLayer[RawConfig]], config: VibeConfigSchema
) -> dict[str, list[ConfigLayerValueWire]]:
    """Collect each field's per-layer values, highest priority first.

    A model's values are keyed on the model they apply to in ``config``, so a
    layer that keeps them under a catalog alias still shows as their source.
    """
    loaded: list[tuple[str, dict[str, Any]]] = []
    for layer in layers:
        try:
            loaded.append((layer.name, (await layer.load()).model_dump(mode="json")))
        except ConfigLayerError:
            continue
    values: dict[str, list[ConfigLayerValueWire]] = {}
    # The models as the merge sees them, without a project config's or agent
    # profile's telemetry opt-in, nor a shared app server or sandbox flag value
    # from a layer other than the user's or the organization's, which the merge
    # drops too.
    shown = with_remote_models(
        without_user_config_only_keys_elsewhere(without_telemetry_opt_ins(loaded))
    )
    for layer_name, data in reversed(shown):
        for name, value in data.items():
            # The default layer materializes an unset threshold; it means "no
            # layer set one" and must not surface in the settings UI.
            if name == AUTO_COMPACT_THRESHOLD and value is None:
                continue
            # The GrowthBook layer carries the catalog filter; it is no setting.
            if name == CATALOG_FILTER_KEY:
                continue
            values.setdefault(name, []).append(
                ConfigLayerValueWire(layer=layer_name, value=value)
            )
        for alias, model in config.layer_models(data).items():
            if not isinstance(alias, str) or not isinstance(model, Mapping):
                continue
            for field in (AUTO_COMPACT_THRESHOLD, MAX_CONTEXT_LENGTH):
                if model.get(field) is None:
                    continue
                path = _model_field_path(alias, field)
                values.setdefault(path, []).append(
                    ConfigLayerValueWire(layer=layer_name, value=model[field])
                )
    return values


def _model_scoped_wire(
    config: VibeConfigSchema,
    layer_values: Mapping[str, list[ConfigLayerValueWire]],
    name: str,
    *,
    description: str,
    path_prefix: str,
    popular: frozenset[str],
    fallback: str | None = None,
) -> ConfigFieldWire:
    """Build the settings row for an int field that lives on the active model.

    Without a layer setting it on the model, the row shows and edits
    ``fallback``, the top-level field the model takes its value from, when one
    exists.
    """
    active_model = config.get_active_model()
    path = _model_field_path(active_model.alias, name, prefix=path_prefix)
    values = list(layer_values.get(path, []))
    if not values and fallback is not None:
        path = f"{path_prefix}/{escape_json_pointer_token(fallback)}"
        values = list(layer_values.get(fallback, []))
    if not values:
        values.append(
            ConfigLayerValueWire(
                layer=DEFAULT_ORIGIN, value=getattr(active_model, name)
            )
        )
    return ConfigFieldWire(
        name=name,
        kind=ConfigFieldKind.INT,
        description=description,
        value=getattr(active_model, name),
        path=path,
        popular=name in popular,
        enum_choices=[],
        layer_values=values,
    )


def build_field_wires(
    config: VibeConfigSchema,
    layer_values: Mapping[str, list[ConfigLayerValueWire]],
    *,
    path_prefix: str = "",
    popular: frozenset[str] = frozenset(),
    locking_layers: frozenset[str] = frozenset(),
) -> list[ConfigFieldWire]:
    """Build the wire description of every config field for the settings UI.

    A field whose value comes from one of ``locking_layers`` (see
    ``locking_layers``) is marked ``locked``.
    """
    json_values = config.model_dump(mode="json")
    hidden = HIDDEN_SETTINGS | hidden_config_keys(config)
    wires: list[ConfigFieldWire] = []
    for name, info in type(config).model_fields.items():
        # A retired setting has no effect, so the UI does not offer it.
        if name in hidden or info.deprecated:
            continue
        kind, choices = classify_annotation(info.annotation)
        value = json_values.get(name)
        path = f"{path_prefix}/{escape_json_pointer_token(name)}"
        values = list(layer_values.get(name, []))
        description = (info.description or "").strip()
        if name == AUTO_COMPACT_THRESHOLD:
            # A model's own threshold wins over the global one from any layer:
            # the row edits it when a layer set one, else the global one.
            wires.append(
                _model_scoped_wire(
                    config,
                    layer_values,
                    name,
                    description=(
                        "Token count before automatic compaction for the active "
                        f"model ({config.get_active_model().alias}). Unset uses "
                        "the default for the model's context window."
                    ),
                    path_prefix=path_prefix,
                    popular=popular,
                    fallback=name,
                )
            )
            continue
        if not info.is_required() and not any(
            entry.layer == DEFAULT_ORIGIN for entry in values
        ):
            values.append(
                ConfigLayerValueWire(
                    layer=DEFAULT_ORIGIN,
                    value=to_jsonable_python(
                        info.get_default(call_default_factory=True)
                    ),
                )
            )
        wires.append(
            ConfigFieldWire(
                name=name,
                kind=kind,
                description=description,
                value=value,
                path=path,
                popular=name in popular,
                enum_choices=list(choices),
                layer_values=values,
            )
        )
    # ``max_context_length`` lives only on models, so it has no top-level
    # field to iterate; surface the active model's window as its own row.
    wires.append(
        _model_scoped_wire(
            config,
            layer_values,
            MAX_CONTEXT_LENGTH,
            description=(
                "Context window of the active model "
                f"({config.get_active_model().alias}). The compaction threshold "
                "defaults to a value derived from it."
            ),
            path_prefix=path_prefix,
            popular=popular,
        )
    )
    return [
        wire.model_copy(
            update={
                "locked": wire.origin in locking_layers,
                "label": label_of(wire.name),
                "group": group_of(wire.name),
            }
        )
        for wire in wires
    ]


_COMBINING_STRATEGIES = frozenset({
    MergeStrategy.CONCAT,
    MergeStrategy.MERGE,
    MergeStrategy.DEEP_MERGE,
})


def _merges(info: FieldInfo) -> bool:
    """Whether lower layers still contribute to the field (CONCAT, MERGE, DEEP_MERGE)."""
    metadata = MergeFieldMetadata.from_field(info)
    return metadata is not None and metadata.merge_strategy in _COMBINING_STRATEGIES


def _model_field_path(alias: str, field: str, *, prefix: str = "") -> str:
    return (
        f"{prefix}/models/{escape_json_pointer_token(alias)}/"
        f"{escape_json_pointer_token(field)}"
    )


def effective_config_response(
    config: VibeConfigSchema, *, bypass_tool_permissions: bool
) -> ConfigEffectiveReadResponse:
    dumped = config.model_dump(mode="json")
    for key in hidden_config_keys(config):
        dumped.pop(key, None)
    # Auto-approve is a session option rather than a config layer, so the
    # session's own decision replaces the configured value.
    dumped["bypass_tool_permissions"] = bypass_tool_permissions
    return ConfigEffectiveReadResponse(config=redact_config(dumped))


def redact_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Hide the credentials a dumped config may hold, keeping its shape.

    Header, environment and MCP argument values are replaced whole, and an MCP
    server's ``command`` and a provider's ``credential_command`` keep only
    their program. Any URL, such as a provider's
    ``api_base`` or an MCP server's ``url``, keeps its host and path but loses
    its user info and query string.
    """
    return _redact(config)


def _redact(value: Any, *, secret: bool = False) -> Any:
    if isinstance(value, Mapping):
        if secret:
            return dict.fromkeys(value, _REDACTED)
        return {
            key: _redact_mcp_servers(item)
            if key == _MCP_SERVERS_KEY
            else _redact_command(_redact(item))
            if key == _CREDENTIAL_COMMAND_KEY
            else _redact(item, secret=key in _SECRET_KEYS)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item, secret=secret) for item in value]
    if secret and value is not None:
        return _REDACTED
    if isinstance(value, str):
        return _redact_url(value)
    return value


def _redact_mcp_servers(servers: Any) -> Any:
    redacted = _redact(servers)
    if not isinstance(redacted, list):
        return redacted
    for server in redacted:
        if isinstance(server, dict) and _MCP_COMMAND_KEY in server:
            server[_MCP_COMMAND_KEY] = _redact_command(server[_MCP_COMMAND_KEY])
    return redacted


def _redact_command(command: Any) -> Any:
    # The program says what runs; what follows it may be a credential.
    match command:
        case str():
            words = command.split(maxsplit=1)
            return f"{words[0]} {_REDACTED}" if len(words) > 1 else command
        case [program, *rest]:
            return [program, *(_REDACTED for _ in rest)]
        case _:
            return command


def _redact_url(value: str) -> str:
    if "://" not in value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return _REDACTED
    if not parts.scheme or not parts.netloc:
        return value
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{_REDACTED}@{netloc.rpartition('@')[2]}"
    query = _REDACTED if parts.query else ""
    return urlunsplit(parts._replace(netloc=netloc, query=query))
