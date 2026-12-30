from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
import copy
from enum import StrEnum
import functools
import os
from pathlib import Path
import tomllib
from types import MappingProxyType
import typing
from typing import Annotated, Any, ClassVar, Final, Self

from dotenv.main import DotEnv, resolve_variables
from jsonpatch import JsonPatchException, apply_patch as apply_json_patch
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from vibe.core.agents.models import (
    BUILTIN_APPROVAL_POLICIES,
    REMOVED_BUILTIN_AGENTS,
    RETIRED_BUILTIN_AGENTS,
    ApprovalPolicyName,
    BuiltinAgentName,
)
from vibe.core.config._catalog_filter import (
    with_remote_models,
    without_settings_on_hidden_models,
)
from vibe.core.config._defaults import (
    DEFAULT_API_RETRY_MAX_ELAPSED_TIME,
    DEFAULT_API_STREAM_IDLE_TIMEOUT,
    DEFAULT_API_TIMEOUT,
    DEFAULT_COMPACTION_REASONING_LIMIT_TOKENS,
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_API_BASE,
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_OUTPUT_LIMIT_RETRIES,
    DEFAULT_SMART_APPROVE_CLASSIFIER_TIMEOUT,
    DEFAULT_THEME,
    DEFAULT_VIBE_BASE_URL,
    SHELL_TOOLS,
)

# DEFAULT_LOG_LEVEL is not imported here to avoid a circular dependency
# (vibe_schema.py imports from vibe.observability.logging). The constant
# lives in vibe.config_values.
from vibe.core.config._model_aliases import (
    CATALOG_LAYER,
    build_alias_index,
    catalog_alias_index,
    defines_model,
    models_on_catalog_ids,
    settings_keys,
    warn_ignored_alias,
)
from vibe.core.config._retired_medium_3_5 import medium_3_5_notice
from vibe.core.config._self_hosted import speech_server, transcription_server
from vibe.core.config._telemetry_off_only import (
    ignored_telemetry_opt_in_warning,
    sets_telemetry_on_off_only,
    without_telemetry_opt_ins,
)
from vibe.core.config._user_config_only import (
    SANDBOX_FLAG_KEY,
    ignored_user_config_only_warnings,
    without_user_config_only_keys_elsewhere,
)
from vibe.core.config.harness_files import get_harness_files_manager
from vibe.core.config.layers.admin import ENFORCED_LAYERS
from vibe.core.config.models import (
    ACTIVE_MODEL_SELECTOR,
    MAX_TIMEOUT_SECONDS,
    THINKING_LEVELS,
    ConnectorConfig,
    ExperimentsConfig,
    MCPServer,
    MissingAPIKeyError,
    ModelConfig,
    OtelRedactionMode,
    ProjectContextConfig,
    ProviderConfig,
    SandboxConfig,
    SessionLoggingConfig,
    TranscribeModelConfig,
    TranscribeProviderConfig,
    TTSModelConfig,
    TTSProviderConfig,
    UtilityFeature,
    UtilityModelsConfig,
    VibeBotLocalToolsEntry,
    normalize_model_configs,
    refuse_bool_seconds,
    refuse_zero_auto_compact_threshold,
    serialize_model_configs,
)
from vibe.core.config.patch import (
    PatchOp,
    RemoveOperationPatch,
    ensure_parent_paths,
    escape_json_pointer_token,
    unescape_json_pointer_token,
)
from vibe.core.config.schema import (
    ConfigSchema,
    WithConcatMerge,
    WithDeepMerge,
    WithReplaceMerge,
    WithShallowMerge,
    WithUnionMerge,
)
from vibe.core.config.shell_timeouts import check_shell_timeout_pair
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.prompts import (
    SystemPrompt,
    UtilityPrompt,
    load_prompt,
    load_system_prompt,
)
from vibe.core.tools.models import ToolPermission
from vibe.core.types import Backend
from vibe.core.utils.matching import name_matches, non_blank_patterns
from vibe.observability.logging import logger
from vibe.permissions import OutsideWorkdirPolicy
from vibe.utils.api_keys import resolve_api_key
from vibe.utils.dotenv_file import expand_without_mistral_key
from vibe.utils.http import ClientCertificate
from vibe.utils.io import decode_bom_or_utf8

# Every shell tool scopes a grant with ``build_session_pattern``, which appends
# " *" to mean "any arguments". Allowlists are matched by prefix equality rather
# than as globs, so the wildcard has to come back off before it is persisted or
# the stored entry matches nothing and the next session prompts again. Windows
# spells the shell ``powershell``/``git_bash``, so keying this on ``bash`` alone
# left permanent approvals silently inert there.
_SESSION_PATTERN_WILDCARD_TOOLS = frozenset({"bash", "git_bash", "powershell"})


def _strip_session_pattern_wildcard(pattern: str) -> str:
    if pattern.endswith(" *"):
        return pattern[:-2]
    return pattern


def stored_tool_allowlist_patterns(
    tool_name: str, patterns: Sequence[str]
) -> list[str]:
    """The ``patterns``, deduplicated, in the form the tool stores them."""
    if tool_name in _SESSION_PATTERN_WILDCARD_TOOLS:
        patterns = [_strip_session_pattern_wildcard(p) for p in patterns]
    return list(dict.fromkeys(patterns))


class EnvValueOrigin(StrEnum):
    """Where a value Vibe itself wrote into ``os.environ`` came from."""

    VIBE_HOME_ENV_FILE = "vibe_home_env_file"


# The origin of every value Vibe itself wrote into ``os.environ``, keyed by
# name. Process-global by design: the record answers "did this environment
# value come from Vibe or from the parent shell?", which only the process
# that performed the write can know. Read it through
# :func:`env_value_origin`.
_ENV_VALUE_ORIGINS: dict[str, tuple[EnvValueOrigin, str, str]] = {}


def record_env_value_origin(
    env_key: str,
    value: str,
    origin: EnvValueOrigin,
    *,
    without_mistral_key: str | None = None,
) -> None:
    """Record where a value Vibe wrote into the environment came from.

    The only writer is the ``.env`` loader, at start. Credential persistence
    never writes ``os.environ``: resolution reads the stores.
    """
    _ENV_VALUE_ORIGINS[env_key] = (
        origin,
        value,
        value if without_mistral_key is None else without_mistral_key,
    )


def env_value_origin(env_key: str) -> EnvValueOrigin | None:
    """The recorded origin of ``env_key``'s value, or ``None``.

    A record matches only while the environment still holds the exact value
    that was written; anything else reads as the parent shell's. Names match
    as the environment matches them (on Windows, whatever the case).
    """
    from vibe.utils.env_names import lookup

    recorded = lookup(_ENV_VALUE_ORIGINS, env_key)
    if recorded is None:
        return None
    origin, value, _ = recorded
    return origin if lookup(os.environ, env_key) == value else None


def values_loaded_from_env_file(*, without_mistral_key: bool = False) -> dict[str, str]:
    """The variables the ``.env`` loader put into ``os.environ`` that still
    hold the value it wrote, by their name in the file.
    """
    from vibe.utils.env_names import lookup

    return {
        name: filtered if without_mistral_key else value
        for name, (origin, value, filtered) in _ENV_VALUE_ORIGINS.items()
        if origin is EnvValueOrigin.VIBE_HOME_ENV_FILE
        and lookup(os.environ, name) == value
    }


def load_dotenv_values(
    env_path: Path = GLOBAL_ENV_FILE.path,
    environ: MutableMapping[str, str] = os.environ,
) -> None:
    # We allow FIFO path to support some environment management solutions (e.g. https://developer.1password.com/docs/environments/local-env-file/)
    if not env_path.is_file() and not env_path.is_fifo():
        return

    # Compute both startup values from one read, even for a FIFO.
    entries = list(DotEnv(env_path, encoding="utf-8").parse())
    env_vars = resolve_variables(entries, override=True)
    # Only injections into the real process environment are recorded: a caller
    # passing a private mapping (tests) did not change where this process's
    # credentials come from.
    record_injection = environ is os.environ
    filtered = expand_without_mistral_key(entries, environ) if record_injection else {}
    # EnvironmentLayer parses VIBE_* case-insensitively, so a non-empty
    # process/shell VIBE_* variable wins over a differently-cased .env entry.
    existing_vibe_upper = {
        k.upper() for k, v in environ.items() if v and k.upper().startswith("VIBE_")
    }
    for key, value in env_vars.items():
        if not value:
            continue
        if environ.get(key) or (
            key.upper().startswith("VIBE_") and key.upper() in existing_vibe_upper
        ):
            # An explicit non-empty process/shell value wins over the .env file.
            continue
        environ[key] = value
        if record_injection:
            record_env_value_origin(
                key,
                value,
                EnvValueOrigin.VIBE_HOME_ENV_FILE,
                without_mistral_key=filtered.get(key, ""),
            )


DEFAULT_PROVIDERS = [
    ProviderConfig(
        name="mistral",
        api_base=DEFAULT_MISTRAL_API_BASE,
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        browser_auth_base_url=DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
        browser_auth_api_base_url=DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
        backend=Backend.MISTRAL,
    ),
    ProviderConfig(
        name="llamacpp",
        api_base="http://127.0.0.1:8080/v1",
        api_key_env_var="",  # NOTE: if you wish to use --api-key in llama-server, change this value
    ),
]

DEFAULT_ACTIVE_MODEL_CONFIG = ModelConfig(
    name="mistral-large-4-0",
    provider="mistral",
    alias="mistral-large-4-0",
    display_name="Mistral Large 4",
    temperature=1.0,
    input_price=0.7,
    output_price=2.1,
    cached_input_price=0.07,
    thinking="high",
    supports_images=True,
    thinking_levels=["low", "medium", "high"],
    max_context_length=1048576,
    auto_compact_threshold=400000,
)

DEFAULT_MODELS = [DEFAULT_ACTIVE_MODEL_CONFIG]

# Sentinel ``active_model`` value meaning "not pinned": the config resolves it to
# the default model (see ``get_active_model``). Kept distinct from pinning the
# alias that happens to be the current default, which is a deliberate choice.
UNPINNED_ACTIVE_MODEL = ""

DEFAULT_TRANSCRIBE_PROVIDERS = [
    TranscribeProviderConfig(
        name="mistral",
        api_base="wss://api.mistral.ai",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
    )
]

DEFAULT_ACTIVE_TRANSCRIBE_MODEL_CONFIG = TranscribeModelConfig(
    name="voxtral-mini-transcribe-realtime-2602",
    provider="mistral",
    alias="voxtral-realtime",
)

DEFAULT_TRANSCRIBE_MODELS = [DEFAULT_ACTIVE_TRANSCRIBE_MODEL_CONFIG]

DEFAULT_TTS_PROVIDERS = [
    TTSProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai",
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
    )
]

DEFAULT_ACTIVE_TTS_MODEL_CONFIG = TTSModelConfig(
    name="voxtral-mini-tts-latest", provider="mistral", alias="voxtral-tts"
)

DEFAULT_TTS_MODELS = [DEFAULT_ACTIVE_TTS_MODEL_CONFIG]


def get_persisted_config() -> dict[str, Any]:
    file = get_harness_files_manager().config_file
    if file is None:
        return {}
    try:
        return tomllib.loads(decode_bom_or_utf8(file.read_bytes()))
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise RuntimeError(f"Invalid TOML in {file}: {e}") from e
    except OSError as e:
        raise RuntimeError(f"Cannot read {file}: {e}") from e


def _unique_by(key: str) -> Callable[[list[Any]], list[Any]]:
    def check(items: list[Any]) -> list[Any]:
        seen: set[str] = set()
        for item in items:
            value = getattr(item, key)
            if value in seen:
                raise ValueError(f"Duplicate {key} {value!r}; must be unique")
            seen.add(value)
        return items

    return check


def _non_empty(items: list[Any]) -> list[Any]:
    if not items:
        raise ValueError(
            "No models are configured. Define at least one model under [[models]]."
        )
    return items


# What a settings entry holds besides settings: the names it is filed under.
_MODEL_ENTRY_NAMES = frozenset({"alias", "name"})


def _removed_model(op: PatchOp) -> tuple[str, bool] | None:
    """The model a removal names, and whether it removes one of its fields
    rather than the whole entry; None for any other op.
    """
    if not isinstance(op, RemoveOperationPatch):
        return None
    match op.path.split("/", 3):
        case ["", "models", token]:
            return unescape_json_pointer_token(token), False
        case ["", "models", token, _]:
            return unescape_json_pointer_token(token), True
        case _:
            return None


def _holds_only_names(key: str, payload: Mapping[str, Any]) -> bool:
    return not defines_model(payload) and all(
        name in _MODEL_ENTRY_NAMES and value == key for name, value in payload.items()
    )


def _with_emptied_entries_removed(
    ops: list[PatchOp], layer_data: Mapping[str, Any]
) -> list[PatchOp]:
    """``ops`` as they apply to ``layer_data``, then the cleanup of what they
    leave empty.

    Read from the result, not predicted from the ops, so their order does not
    matter:

    - a removal of a model field that is no longer there does nothing, rather
      than failing the write: another session may have removed it already;
    - an entry a removal touched that is left with only its names goes: it
      adjusts nothing, and would warn as ignored settings once its model leaves
      the catalog. A whole model keeps its entry;
    - a ``models`` table those removals leave empty, a whole entry's removal
      included, goes, rather than stay in the file as an empty ``[models]``.

    A write this cannot follow is returned as it is, for the layer to report.
    """
    sentinel = object()
    document = ensure_parent_paths(dict(layer_data), ops)
    kept: list[PatchOp] = []
    touched: list[str] = []
    try:
        for op in ops:
            if (removed := _removed_model(op)) is not None:
                key, of_a_field = removed
                missing = JsonPointer(op.path).resolve(document, sentinel) is sentinel
                if of_a_field and missing:
                    continue
                touched.append(key)
            # A copy: applying the op's own value would let a later op of the
            # batch change the caller's op, which is expanded more than once.
            patch = copy.deepcopy(op.to_json_patch())
            document = apply_json_patch(document, [patch], in_place=True)
            kept.append(op)
    except (JsonPatchException, JsonPointerException):
        return ops
    models = document.get("models")
    if not touched or not isinstance(models, MutableMapping):
        return kept
    target = kept[0].target_layer_name
    for key in dict.fromkeys(touched):
        payload = models.get(key)
        if isinstance(payload, Mapping) and _holds_only_names(key, payload):
            del models[key]
            kept.append(
                RemoveOperationPatch(
                    path=f"/models/{escape_json_pointer_token(key)}",
                    target_layer_name=target,
                )
            )
    if not models:
        kept.append(RemoveOperationPatch(path="/models", target_layer_name=target))
    return kept


def _without_orphan_model_overrides(
    data: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Drop model overrides that no layer completes, and name them.

    A merged entry that is still not a whole model (``defines_model``) only
    adjusts a model nothing defines (a retired catalog model, an ended
    experiment, a typo); it cannot validate, so it is left out for the rest of
    the config to load, and applies again if the model returns.
    """
    models = data.get("models")
    if not isinstance(models, Mapping):
        return data, []
    orphans = [alias for alias, payload in models.items() if not defines_model(payload)]
    if not orphans:
        return data, []
    kept = {alias: payload for alias, payload in models.items() if alias not in orphans}
    return {**data, "models": kept}, orphans


def _without_blank_tool_patterns(
    data: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Drop blank ``enabled_tools``/``disabled_tools`` entries, and say so.

    A blank entry matches no tool, so ``enabled_tools = [""]`` would hide every
    tool. The field validator drops them too; this pass also names what was
    dropped.
    """
    warnings: list[str] = []
    for key in ("enabled_tools", "disabled_tools"):
        patterns = data.get(key)
        if not isinstance(patterns, list) or not all(
            isinstance(pattern, str) for pattern in patterns
        ):
            continue
        kept = non_blank_patterns(patterns)
        if kept == patterns:
            continue
        data = {**data, key: kept}
        message = f"{key}: blank entries are ignored."
        if key == "enabled_tools" and not kept:
            message += " Nothing else is listed, so no tool is filtered out."
        warnings.append(message)
    return data, warnings


def _without_blank_thinking_levels(
    data: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Drop thinking values that are not words, and say which.

    Any word is a level, but a blank or a number is none: one such typo must
    not stop the config from loading, or the session could not open, and the
    pickers that would fix it with it. The model then runs at its default level
    until the user picks one.
    """
    models = data.get("models")
    if not isinstance(models, Mapping):
        return data, []
    warnings: list[str] = []
    kept: dict[str, Any] = {}
    for alias, payload in models.items():
        if not isinstance(payload, Mapping):
            kept[alias] = payload
            continue
        payload = dict(payload)
        if "thinking" in payload and not _is_word(thinking := payload["thinking"]):
            del payload["thinking"]
            warnings.append(
                f"Model '{alias}': thinking {thinking!r} is not a level; using the "
                "model's default. Pick another thinking level."
            )
        levels = payload.get("thinking_levels")
        if isinstance(levels, list) and not all(map(_is_word, levels)):
            words = [level for level in levels if _is_word(level)]
            if words:
                payload["thinking_levels"] = words
            else:
                del payload["thinking_levels"]
            ignored = ", ".join(repr(level) for level in levels if not _is_word(level))
            warnings.append(f"Model '{alias}': thinking_levels {ignored} ignored.")
        kept[alias] = payload
    if not warnings:
        return data, []
    return {**data, "models": kept}, warnings


def _is_word(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _expand_paths(v: Any) -> list[Path]:
    if not v:
        return []
    return [Path(p).expanduser().resolve() for p in v]


def _normalize_tool_configs(v: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(v, dict):
        return {}
    return {name: cfg if isinstance(cfg, dict) else {} for name, cfg in v.items()}


def _reject_invalid_shell_timeouts(
    tools: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """A shell tool's `default_timeout` and `max_timeout_seconds` are finite
    numbers of seconds above 0, and the default is not above the maximum. A
    default set alone runs under Vibe's own maximum when within it; any other
    partial pair is a configuration error, and a default above the maximum is
    not lowered quietly.

    Checked here so a config fails at load; the unified harness's own rule is
    `bash_timeout` in the local harness's `vibe/_shell_tools.py`.
    """
    for name in SHELL_TOOLS:
        check_shell_timeout_pair(name, tools.get(name, {}))
    return tools


def _reject_unknown_tool_permissions(
    tools: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Tool settings are otherwise only validated when a session builds them."""
    for name, settings in tools.items():
        if "permission" not in settings:
            continue
        permission = settings["permission"]
        if isinstance(permission, str) and permission in ToolPermission:
            continue
        allowed = ", ".join(repr(member.value) for member in ToolPermission)
        raise ValueError(
            f"tools.{name}: permission {permission!r} is not one of {allowed}."
        )
    return tools


_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


def _normalize_log_level(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    normalized = value.strip().upper()
    if normalized not in _LOG_LEVELS:
        raise ValueError(
            f"Invalid log level {value!r}; expected one of {sorted(_LOG_LEVELS)}"
        )
    return normalized


@functools.cache
def _mistral_efforts() -> frozenset[str]:
    """The efforts the Mistral SDK puts on the wire; it leaves any other out."""
    from mistralai.client.models import ReasoningEffort

    return frozenset(
        value
        for member in typing.get_args(ReasoningEffort)
        for value in typing.get_args(member)
        if isinstance(value, str)
    )


def _mistral_thinking_levels() -> list[str]:
    """The SDK's efforts as Vibe names them: the standard levels in order, then its own."""
    efforts = {"off" if effort == "none" else effort for effort in _mistral_efforts()}
    standard = [level for level in THINKING_LEVELS if level in efforts]
    return [*standard, *sorted(efforts - set(standard))]


# The layers that may lock a model (``ModelConfig.requires``): the lock follows
# the user's plan, which a user or project file must neither set nor lift.
_REQUIREMENT_LAYERS: frozenset[str] = frozenset({CATALOG_LAYER})


VIBE_BOT_CEILING_KEY: Final = "vibe_bot_max_approval_policy"
# Gabriel's decision (24 Nov): a Vibebot session works alone, so it runs smart
# approve unless the user lowers it. Smart approve still asks on risky actions.
VIBE_BOT_DEFAULT_CEILING: Final = ApprovalPolicyName.SMART_APPROVE
VIBE_BOT_LOCAL_TOOLS_KEY: Final = "vibe_bot_local_tools"
VIBE_BOT_LOCAL_TOOL_MAX_BYTES_KEY: Final = "vibe_bot_local_tool_max_bytes"
# Vibebot is behind its flag: these settings stay out of the settings screens,
# the published schema and exported configs.
VIBE_BOT_KEYS: frozenset[str] = frozenset({
    VIBE_BOT_CEILING_KEY,
    VIBE_BOT_LOCAL_TOOLS_KEY,
    VIBE_BOT_LOCAL_TOOL_MAX_BYTES_KEY,
})
# The sandbox is behind its flag: these settings stay out of the published
# schema, and out of the settings screens and exported configs while it is off.
SANDBOX_KEYS: frozenset[str] = frozenset({"sandbox", SANDBOX_FLAG_KEY})
# What the bot may call on this machine: only the user's own files set it,
# never a repository, a session's overrides, a remote layer or an admin.
_VIBE_BOT_LOCAL_TOOL_KEYS: frozenset[str] = frozenset({
    VIBE_BOT_LOCAL_TOOLS_KEY,
    VIBE_BOT_LOCAL_TOOL_MAX_BYTES_KEY,
})
_VIBE_BOT_LOCAL_TOOL_LAYERS: frozenset[str] = frozenset({
    "default",
    "user-fragments-toml",
    "user-toml",
    "user-supplied",
})
# Only the user's own config sets how much a Vibebot-started session may do on
# this machine, and an enforced layer may only tighten it: never a repository or
# a session's overrides.
_VIBE_BOT_CEILING_LAYERS: frozenset[str] = frozenset({
    "default",
    "user-fragments-toml",
    "user-toml",
    "user-supplied",
    *ENFORCED_LAYERS,
})


_POLICY_STRICTNESS: Mapping[str, int] = {
    ApprovalPolicyName.ASK: 0,
    ApprovalPolicyName.ACCEPT_EDITS: 1,
    ApprovalPolicyName.SMART_APPROVE: 2,
    ApprovalPolicyName.AUTO_APPROVE: 3,
}


def _without_vibe_bot_ceiling(
    layers: list[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """Only the user's own config sets the ceiling; an admin's applies only
    where it is stricter than what the layers below it set.
    """
    prepared: list[tuple[str, dict[str, Any]]] = []
    below = VIBE_BOT_DEFAULT_CEILING.value
    for name, data in layers:
        value = data.get(VIBE_BOT_CEILING_KEY)
        if value is None:
            prepared.append((name, data))
            continue
        allowed = name in _VIBE_BOT_CEILING_LAYERS and (
            name not in ENFORCED_LAYERS
            or _POLICY_STRICTNESS.get(str(value), -1) < _POLICY_STRICTNESS.get(below, 0)
        )
        if allowed:
            below = str(value)
            prepared.append((name, data))
        else:
            prepared.append((
                name,
                {k: v for k, v in data.items() if k != VIBE_BOT_CEILING_KEY},
            ))
    return prepared


def _without_vibe_bot_local_tools(
    layers: list[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    return [
        (
            name,
            data
            if name in _VIBE_BOT_LOCAL_TOOL_LAYERS
            or _VIBE_BOT_LOCAL_TOOL_KEYS.isdisjoint(data)
            else {k: v for k, v in data.items() if k not in _VIBE_BOT_LOCAL_TOOL_KEYS},
        )
        for name, data in layers
    ]


def _without_requirements(data: dict[str, Any]) -> dict[str, Any]:
    models = normalize_model_configs(data.get("models"))
    if not isinstance(models, Mapping) or not any(
        isinstance(payload, Mapping) and "requires" in payload
        for payload in models.values()
    ):
        return data
    return {
        **data,
        "models": {
            alias: {key: value for key, value in payload.items() if key != "requires"}
            if isinstance(payload, Mapping)
            else payload
            for alias, payload in models.items()
        },
    }


class VibeConfigSchema(ConfigSchema):  # noqa: PLR0904 - the effective config read by every caller
    # Fields a runtime layer populates (model catalog, GrowthBook, managed
    # shell), never the user's files. The settings UI hides them; declare a new
    # one here, not in a second list.
    RUNTIME_INJECTED_FIELDS: ClassVar[frozenset[str]] = frozenset({
        "catalog_default_model",
        "catalog_model_aliases",
        "catalog_recommended_model",
        "managed_shell_tools_enabled",
        "model_system_prompts",
        "smart_approve_available",
        "smart_approve_in_app_server",
        "system_prompt_behavior",
    })

    _validation_warnings: list[str] = PrivateAttr(default_factory=list)
    # Missing-model notices, logged by whoever reads them rather than at
    # validation: startup validates the config before the cached experiment
    # and catalog models apply, when a model they provide is still missing.
    _missing_model_warnings: list[str] = PrivateAttr(default_factory=list)
    # The pin the fallback replaced, so validate_merged can skip the orphan
    # notice for the same alias.
    _missing_pin: str = PrivateAttr(default="")
    # Models left out because no layer defines their provider (alias ->
    # provider), so the missing-pin notice can name the cause it knows.
    _unconfigured_providers: dict[str, str] = PrivateAttr(default_factory=dict)
    _alias_targets: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def validation_warnings(self) -> tuple[str, ...]:
        return tuple(self._validation_warnings)

    @property
    def missing_model_warnings(self) -> tuple[str, ...]:
        """The notices for a pinned or configured model no layer provides."""
        return tuple(self._missing_model_warnings)

    @classmethod
    def defines_entry(cls, key: str, payload: Any) -> bool:
        return key != "models" or defines_model(payload)

    @classmethod
    def prepare_layers(
        cls, layers: list[tuple[str, dict[str, Any]]]
    ) -> list[tuple[str, dict[str, Any]]]:
        layers = without_user_config_only_keys_elsewhere(
            without_telemetry_opt_ins([
                (name, _with_policy_default(data)) for name, data in layers
            ])
        )
        layers = without_settings_on_hidden_models(layers, with_remote_models(layers))
        layers = _without_vibe_bot_local_tools(_without_vibe_bot_ceiling(layers))
        layers = [
            (name, data if name in _REQUIREMENT_LAYERS else _without_requirements(data))
            for name, data in layers
        ]
        targets = catalog_alias_index(layers).targets
        if not targets:
            return layers
        prepared: list[tuple[str, dict[str, Any]]] = []
        for name, data in layers:
            models = normalize_model_configs(data.get("models"))
            if name != CATALOG_LAYER and isinstance(models, Mapping):
                data = {**data, "models": models_on_catalog_ids(models, targets)}
            prepared.append((name, data))
        return prepared

    def expand_layer_write(
        self, op: PatchOp, layer_data: Mapping[str, Any]
    ) -> list[PatchOp]:
        ops = [self.layer_write_op(op, layer_data)]
        # A field reset must clear every entry of the model that sets it,
        # or the leftover alias value still applies after the merge.
        match op.path.split("/", 3):
            case ["", "models", token, field] if isinstance(op, RemoveOperationPatch):
                key = unescape_json_pointer_token(token)
                models = normalize_model_configs(layer_data.get("models"))
                if not isinstance(models, Mapping):
                    return ops
                name = unescape_json_pointer_token(field)
                seen = {ops[0].path}
                for candidate in settings_keys(models, key, self._alias_targets):
                    payload = models.get(candidate)
                    if not isinstance(payload, Mapping) or name not in payload:
                        continue
                    path = "/".join([
                        "",
                        "models",
                        escape_json_pointer_token(candidate),
                        field,
                    ])
                    if path not in seen:
                        seen.add(path)
                        ops.append(op.model_copy(update={"path": path}))
        return ops

    def expand_layer_writes(
        self, operations: Sequence[PatchOp], layer_data: Mapping[str, Any]
    ) -> list[PatchOp]:
        ops = super().expand_layer_writes(operations, layer_data)
        if not any(_removed_model(op) is not None for op in ops):
            return ops
        return _with_emptied_entries_removed(ops, layer_data)

    def layer_write_op(self, op: PatchOp, layer_data: Mapping[str, Any]) -> PatchOp:
        update: dict[str, Any] = {}
        match op.path.split("/", 3):
            case ["", "models", token, *rest]:
                key = unescape_json_pointer_token(token)
                models = normalize_model_configs(layer_data.get("models"))
                if isinstance(models, Mapping):
                    keys = settings_keys(models, key, self._alias_targets)
                    layer_key = keys[0] if keys else key
                    if isinstance(op, RemoveOperationPatch) and rest:
                        # A remove must land where the field actually is, not
                        # where a set would go.
                        field = unescape_json_pointer_token(rest[0])
                        for candidate in keys or [key]:
                            payload = models.get(candidate)
                            if isinstance(payload, Mapping) and field in payload:
                                layer_key = candidate
                                break
                    if layer_key != key:
                        update["path"] = "/".join([
                            "",
                            "models",
                            escape_json_pointer_token(layer_key),
                            *rest,
                        ])
                        # A whole-entry upsert carries the model's alias: it
                        # must match the key the layer uses, or the patched
                        # layer fails to normalize.
                        value = getattr(op, "value", None)
                        if (
                            not rest
                            and isinstance(value, Mapping)
                            and isinstance(value.get("alias"), str)
                            and value["alias"] != layer_key
                        ):
                            update["value"] = {**value, "alias": layer_key}
            case ["", "active_model"]:
                # While a rollout keeps a model's settings under an old name
                # in a file, the pin names the model the way that file does:
                # an older Vibe without the catalog, sharing the file, still
                # resolves it.
                value = getattr(op, "value", None)
                if isinstance(value, str):
                    models = normalize_model_configs(layer_data.get("models"))
                    if isinstance(models, Mapping):
                        keys = settings_keys(models, value, self._alias_targets)
                        if keys and keys[0] != value:
                            update["value"] = keys[0]
            case _:
                pass
        return op.model_copy(update=update) if update else op

    @property
    def catalog_aliases(self) -> Mapping[str, str]:
        """Each catalog alias that selects a model, mapped to the model's key."""
        return MappingProxyType(self._alias_targets)

    def layer_models(self, layer_data: Mapping[str, Any]) -> Mapping[str, Any]:
        """A layer's model entries keyed on the model each one applies to.

        An entry keyed on a catalog alias is merged into its model's, in the
        order ``prepare_layers`` uses.
        """
        models = normalize_model_configs(layer_data.get("models"))
        if not isinstance(models, Mapping):
            return {}
        return models_on_catalog_ids(models, self._alias_targets)

    def resolve_model_name(self, name: str) -> str:
        """The model key ``name`` selects: itself, or the model a catalog alias
        names.
        """
        if name in self.models:
            return name
        return self._alias_targets.get(name, name)

    def check_layer_keys(self, layers: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
        from vibe.core.config._setting_keys import (
            KeyIssueKind,
            UnusedConfigKeysError,
            check_strict_config_env,
            find_unused_keys,
            notice,
        )

        for name, data in layers:
            if sets_telemetry_on_off_only(name, data):
                warning = ignored_telemetry_opt_in_warning(name)
                logger.warning(warning)
                self._validation_warnings.append(warning)
            for warning in ignored_user_config_only_warnings(
                name, _with_policy_default(dict(data))
            ):
                logger.warning(warning)
                self._validation_warnings.append(warning)
        check_strict_config_env()
        issues = find_unused_keys(type(self), layers)
        if not issues:
            return
        # A plugin's MCP tool, unseen here, may be what a tool filter names.
        refused = [issue for issue in issues if issue.kind is not KeyIssueKind.NO_TOOL]
        if self.strict_config and refused:
            raise UnusedConfigKeysError(refused)
        for issue in issues:
            logger.warning(
                "Config setting ignored: %s (%s)", issue.describe(), issue.layer
            )
        self._validation_warnings.extend(notice(issues))

    def report_load_warnings(self, warnings: Sequence[str]) -> None:
        self._validation_warnings.extend(warnings)

    @classmethod
    def validate_merged(
        cls,
        data: dict[str, Any],
        *,
        origins: dict[str, str],
        defined_entries: dict[str, dict[str, tuple[str, ...]]],
    ) -> Self:
        data, orphans = _without_orphan_model_overrides(data)
        data, thinking_warnings = _without_blank_thinking_levels(data)
        data, tool_pattern_warnings = _without_blank_tool_patterns(data)
        config = super().validate_merged(
            data, origins=origins, defined_entries=defined_entries
        )
        for message in [*thinking_warnings, *tool_pattern_warnings]:
            logger.warning("%s", message)
            config._validation_warnings.append(message)
        # The missing-pin warning already named a pinned orphan: one notice
        # per model, not one per config value. Only the fallback's own alias
        # is skipped: settings under an alias two models claim stay orphaned
        # and keep their warning.
        for alias in orphans:
            if alias == config._missing_pin:
                continue
            message = (
                f"Settings for model '{alias}' are ignored: no such model is available."
            )
            config._validation_warnings.append(message)
            config._missing_model_warnings.append(message)
        # Checks that depend on where allowed_models came from run here: model
        # validators run before origins are assigned.
        config._warn_unmatched_allowed_models()
        if (
            config.origin_of("allowed_models") in ENFORCED_LAYERS
            and config.allowed_models
            and not config.available_models()
        ):
            left_out = "".join(
                f" Model '{alias}' was left out: provider '{provider}' is not"
                " configured."
                for alias, provider in config._unconfigured_providers.items()
            )
            raise ValueError(
                "Admin allowed_models matches none of the configured models." + left_out
            )
        # Read after the merge: only then is it known which models the
        # catalog defines.
        if notice := medium_3_5_notice(config):
            config._validation_warnings.append(notice)
        return config

    # Models
    active_model: Annotated[str, WithReplaceMerge()] = Field(
        default=UNPINNED_ACTIVE_MODEL,
        description=(
            "The model new sessions use, by its alias in `models`. Empty uses the"
            " default model."
        ),
    )
    # Other names for catalog models (model ID -> names), populated at runtime
    # by the model catalog layer: a pin on one of them selects that model.
    catalog_model_aliases: Annotated[dict[str, list[str]], WithReplaceMerge()] = Field(
        default_factory=dict
    )
    # The catalog's recommended model ID, populated at runtime by the model
    # catalog layer: the default below the catalog filter's.
    catalog_recommended_model: Annotated[str, WithReplaceMerge()] = ""
    # The default GrowthBook picks among the catalog's models, populated at
    # runtime by the catalog filter: the default above the recommendation.
    catalog_default_model: Annotated[str, WithReplaceMerge()] = ""
    providers: Annotated[list[ProviderConfig], WithUnionMerge(merge_key="name")] = (
        Field(
            default_factory=lambda: list(DEFAULT_PROVIDERS),
            description=(
                "The API endpoints models are served from (base URL, API key"
                " variable). Each model in `models` names one by `provider`; an"
                " entry replaces the built-in provider of the same name."
            ),
        )
    )
    models: Annotated[
        dict[str, ModelConfig],
        # Keyed by alias internally so per-model patches can deep-merge.
        # Sparse default-model overrides are completed by DefaultConfigLayer at
        # merge time; here we only normalize the list / alias map into the map shape.
        WithDeepMerge(),
        BeforeValidator(normalize_model_configs),
        AfterValidator(_non_empty),
    ] = Field(
        default_factory=lambda: normalize_model_configs(DEFAULT_MODELS),
        description=(
            "The models you can pick, each with its provider, alias and request"
            " settings. Entries add to or adjust the built-in models."
        ),
    )
    allowed_models: Annotated[list[str], WithReplaceMerge()] = Field(
        default_factory=list,
        description=(
            "An explicit list of model names/patterns to allow. If set, only these"
            " models are selectable. An empty list allows all configured models."
            " Supports glob patterns (e.g., 'mistral-*') and regex with 're:' prefix."
        ),
    )
    compaction_model: Annotated[ModelConfig | None, WithShallowMerge()] = None
    vision_model: Annotated[ModelConfig | None, WithShallowMerge()] = Field(
        default=None,
        description=(
            "Vision-capable model that describes attached images for an active"
            " model that cannot see them. Only needed to override the default,"
            " which is any vision-capable model on the active model's own"
            " provider; set this to reach a different provider."
        ),
    )
    # Shallow: a layer setting one feature must not reset the other.
    utility_models: Annotated[UtilityModelsConfig, WithShallowMerge()] = Field(
        default_factory=UtilityModelsConfig,
        description=(
            "Per-feature model for secondary completions (session titles, the"
            " smart-approve classifier). Each value is a model alias from 'models'"
            f" or '{ACTIVE_MODEL_SELECTOR}' to use the session's active model."
            " Unset leaves the feature on automatic selection."
        ),
    )
    auto_compact_threshold: Annotated[int | None, WithReplaceMerge()] = Field(
        default=None,
        gt=0,
        description=(
            "Token count before automatic compaction for models without their "
            "own threshold. Unset uses each model's default, derived from its "
            "context window. A threshold outside the range the window allows is "
            "moved into that range, with a warning."
        ),
    )
    active_transcribe_model: Annotated[str, WithReplaceMerge()] = (
        DEFAULT_ACTIVE_TRANSCRIBE_MODEL_CONFIG.alias
    )
    transcribe_providers: Annotated[
        list[TranscribeProviderConfig], WithUnionMerge(merge_key="name")
    ] = Field(default_factory=lambda: list(DEFAULT_TRANSCRIBE_PROVIDERS))
    transcribe_models: Annotated[
        list[TranscribeModelConfig],
        WithUnionMerge(merge_key="alias"),
        AfterValidator(_unique_by("alias")),
    ] = Field(default_factory=lambda: list(DEFAULT_TRANSCRIBE_MODELS))
    active_tts_model: Annotated[str, WithReplaceMerge()] = (
        DEFAULT_ACTIVE_TTS_MODEL_CONFIG.alias
    )
    tts_providers: Annotated[
        list[TTSProviderConfig], WithUnionMerge(merge_key="name")
    ] = Field(default_factory=lambda: list(DEFAULT_TTS_PROVIDERS))
    tts_models: Annotated[
        list[TTSModelConfig],
        WithUnionMerge(merge_key="alias"),
        AfterValidator(_unique_by("alias")),
    ] = Field(default_factory=lambda: list(DEFAULT_TTS_MODELS))

    # Tools
    tools: Annotated[
        dict[str, dict[str, Any]],
        WithDeepMerge(),
        BeforeValidator(_normalize_tool_configs),
        AfterValidator(_reject_invalid_shell_timeouts),
        AfterValidator(_reject_unknown_tool_permissions),
    ] = Field(default_factory=dict)
    outside_workdir: Annotated[OutsideWorkdirPolicy, WithReplaceMerge()] = Field(
        default=OutsideWorkdirPolicy.ASK,
        description=(
            "What happens when a file or shell tool call reaches a path outside the"
            " working directory and its added directories: 'ask' prompts for"
            " approval, 'deny' refuses the call and tells the agent why, so it keeps"
            " working. Allowlisted paths are unaffected. Override per tool with"
            " 'outside_workdir' under [tools.<name>]."
        ),
    )
    enabled_tools: Annotated[
        list[str], WithReplaceMerge(), AfterValidator(non_blank_patterns)
    ] = Field(
        default_factory=list,
        description=(
            "An explicit list of tool names/patterns to enable. If set, only these"
            " tools will be active. Supports glob patterns (e.g., 'serena_*') and"
            " regex with 're:' prefix (e.g., 're:^serena_.*')."
        ),
    )
    disabled_tools: Annotated[
        list[str], WithConcatMerge(), AfterValidator(non_blank_patterns)
    ] = Field(
        default_factory=list,
        description=(
            "A list of tool names/patterns to disable after 'enabled_tools' filtering. "
            "Supports glob patterns and regex with 're:' prefix."
        ),
    )
    mcp_servers: Annotated[
        list[MCPServer],
        WithUnionMerge(merge_key="name"),
        AfterValidator(_unique_by("name")),
    ] = Field(
        default_factory=list, description="Preferred MCP server configuration entries."
    )
    enable_connectors: Annotated[bool, WithReplaceMerge()] = True
    enable_mcp: Annotated[bool, WithReplaceMerge()] = True
    experimental_enable_document_library_connector: Annotated[
        bool, WithReplaceMerge()
    ] = Field(
        default=False,
        description=(
            "Experimental: expose the Mistral document_library connector and its"
            " MCP tools. Off by default while the backend endpoints are"
            " stabilized; when enabled, document_library is requested from the"
            " connector bootstrap alongside web_search."
        ),
    )
    experimental_enable_mistral_mcp_connector: Annotated[bool, WithReplaceMerge()] = (
        Field(
            default=False,
            description=(
                "Experimental: expose the Mistral MCP builtin connector and its"
                " tools. Rolled out through the vibe_cli_mistral_mcp_connector"
                " GrowthBook experiment."
            ),
        )
    )
    connectors: Annotated[list[ConnectorConfig], WithUnionMerge(merge_key="name")] = (
        Field(
            default_factory=list,
            description="Per-connector settings (disable, disabled_tools).",
        )
    )

    # Agents
    agent_paths: Annotated[list[Path], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "Additional directories to search for custom agent profiles. "
            "Each path may be absolute or relative to the current working directory."
        ),
    )
    enabled_agents: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "An explicit list of agent names/patterns to enable. If set, only these"
            " agents will be available. Supports glob patterns (e.g., 'custom-*')"
            " and regex with 're:' prefix."
        ),
    )
    disabled_agents: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "A list of agent names/patterns to disable. Ignored if 'enabled_agents'"
            " is set. Supports glob patterns and regex with 're:' prefix."
        ),
    )
    default_agent: Annotated[str, WithReplaceMerge()] = Field(
        default=BuiltinAgentName.DEFAULT,
        description=(
            "Agent to use when no --agent flag is passed: 'default' (Vibe's own "
            "instructions and tools) or a custom agent. An approval policy "
            "name here (ask, accept-edits, smart-approve, auto-approve) still sets "
            "default_approval_policy, as before agents and policies were split."
        ),
    )
    default_approval_policy: Annotated[str, WithReplaceMerge()] = Field(
        default=ApprovalPolicyName.ACCEPT_EDITS,
        description=(
            "Approval policy to use when no --approval-policy flag is passed and "
            "the agent names none. Builtin: ask, accept-edits, smart-approve, "
            "auto-approve. Applies in both interactive and programmatic "
            "(-p/--prompt) mode."
        ),
    )
    approval_timeout_seconds: Annotated[int | None, WithReplaceMerge()] = Field(
        default=None,
        ge=0,
        description=(
            "Seconds an unanswered tool approval prompt waits before being denied "
            "automatically so the agent can continue. Unset uses the mode default "
            "(300s in smart-approve; disabled in other modes). 0 disables the "
            "timeout in every mode. Any positive value applies in every mode."
        ),
    )
    smart_approve_classifier_timeout_seconds: Annotated[
        float, WithReplaceMerge(), BeforeValidator(refuse_bool_seconds)
    ] = Field(
        default=DEFAULT_SMART_APPROVE_CLASSIFIER_TIMEOUT,
        gt=0,
        le=MAX_TIMEOUT_SECONDS,
        allow_inf_nan=False,
        description=(
            "Seconds Smart Approve waits for its classifier model to judge one tool "
            "call. When it runs out, Vibe asks you instead. Raise it for a slow or "
            "local classifier model (utility_models.smart_approve)."
        ),
    )
    vibe_bot_max_approval_policy: Annotated[str, WithReplaceMerge()] = Field(
        default=VIBE_BOT_DEFAULT_CEILING,
        description=(
            "The most a Vibebot thread may let a session it starts on this machine "
            "do: ask, accept-edits, smart-approve (the default), or auto-approve. "
            "Such a session runs the stricter of this and the policy the bot asks "
            "for; set it to ask to approve every action yourself."
        ),
    )
    vibe_bot_local_tools: Annotated[
        list[VibeBotLocalToolsEntry], WithReplaceMerge()
    ] = Field(
        default_factory=list,
        description=(
            "The local MCP tools a Vibebot thread may call on this machine, by "
            "server and tool name or glob. None by default. A call runs the "
            "strictest of the entry's approval and vibe_bot_max_approval_policy. "
            "Under smart-approve, a tool runs without asking when it is read-only "
            "as the server declares it (MCP readOnlyHint, the server's own claim): "
            "list only servers you trust to say so."
        ),
    )
    vibe_bot_local_tool_max_bytes: Annotated[int, WithReplaceMerge()] = Field(
        default=8 * 1024,
        gt=0,
        le=64 * 1024,
        description=(
            "The most text a local tool call returns to Vibebot, in bytes; the "
            "rest is cut and the answer says so."
        ),
    )
    # Kept off by default so smart approve ships dark until a cohort is opted in.
    # The vibe_cli_default_agent experiment makes a policy the default through
    # default_agent, which names a policy there.
    smart_approve_available: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Expose the smart-approve policy in the picker/cycle. "
            "Set by the vibe_cli_smart_approve experiment; does not change the default."
        ),
    )
    enable_auto_approve: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Allow the auto-approve (YOLO) mode: the 'auto-approve' policy and the "
            "--auto-approve/--yolo flag. When false, no policy with the 'yolo' safety "
            "level is available and the flag and bypass_tool_permissions are ignored "
            "(per-tool permissions still apply). Intended for admin-managed "
            "(enterprise) config to forbid auto-approving tool calls."
        ),
    )
    experimental_enable_sandbox: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: offer the OS sandbox for shell commands and its"
            " [sandbox] settings. Only your config.toml (or config.d), your"
            " organization's config or the vibe_cli_sandbox experiment sets it;"
            " a project's .vibe/config.toml or an agent profile cannot."
        ),
    )
    # Deep: a layer overrides only the switches and filesystem rules it names,
    # so a lower layer cannot drop or reopen a rule the admin layer sets.
    sandbox: Annotated[SandboxConfig, WithDeepMerge()] = Field(
        default_factory=SandboxConfig,
        description=(
            "Experimental: OS sandbox for shell commands: whether it is on,"
            " whether sandboxed commands skip approval, whether the agent may ask"
            " to run a blocked command outside it, and the filesystem and network"
            " rules. Needs experimental_enable_sandbox."
        ),
    )

    # Skills
    skill_paths: Annotated[
        list[Path], WithConcatMerge(), BeforeValidator(_expand_paths)
    ] = Field(
        default_factory=list,
        description=(
            "Additional directories to search for skills. "
            "Each path may be absolute or relative to the current working directory."
        ),
    )
    enabled_skills: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "An explicit list of skill names/patterns to enable. If set, only these"
            " skills will be active. Supports glob patterns (e.g., 'search-*') and"
            " regex with 're:' prefix."
        ),
    )
    disabled_skills: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "A list of skill names/patterns to disable. Ignored if 'enabled_skills'"
            " is set. Supports glob patterns and regex with 're:' prefix."
        ),
    )
    enabled_plugins: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "Names of installed plugins to turn on. The highest config layer"
            " that lists a plugin in this list or 'disabled_plugins' decides it"
            " (admin, environment, project, then user); within one layer"
            " 'disabled_plugins' wins."
        ),
    )
    disabled_plugins: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list,
        description=(
            "Names of installed plugins to disable. A disabled plugin stays"
            " installed but contributes nothing to sessions. The highest config"
            " layer that lists a plugin here or in 'enabled_plugins' decides it."
        ),
    )
    experimental_enable_remote_plugins: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: sync the plugins that are on in your Mistral plugin"
            " library onto this machine, and load them in sessions."
        ),
    )
    experimental_enable_registry_skills: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: pull shared workspace skills from Mistral"
            " (api.mistral.ai) and make them available alongside local skills."
            " Requires a Mistral provider and API key. On a name collision the"
            " project's skills win over global ones, skill_paths included, and"
            " within a scope a local skill wins over a shared one. Builtin skills"
            " are named vibe:<name>, so they never collide."
        ),
    )
    enable_model_catalog: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "List the models of Mistral's model catalog, fetched from the"
            " Mistral provider and cached per account on disk. Requires a"
            " Mistral provider and API key; without them, or when the fetch"
            " fails, Vibe uses the built-in models. A server off Mistral's"
            " public API (self-hosted, private cloud, or the server a sign-in"
            " moved the session to) that has no catalog (404) gets the chat"
            " models its /v1/models lists instead."
        ),
    )
    enable_builtin_models: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Offer the built-in model, Mistral Large 4, when the model catalog"
            " lists none. Turn off for a self-hosted Mistral deployment that"
            " does not serve it, and define the"
            " models it serves under [[models]]: with no model left, the"
            " config is refused."
        ),
    )
    experimental_enable_bash_descriptions: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Let the agent add a short description to each bash command, which"
            " clients may show in place of the command. Read when a session"
            " opens."
        ),
    )
    experimental_enable_final_message_guidance: Annotated[bool, WithReplaceMerge()] = (
        Field(
            default=False,
            description=(
                "Experimental: tell the agent to end each turn with a final message"
                " that stands on its own, since clients may fold the text written"
                " before its last tool call. Set by the"
                " vibe_cli_final_message_guidance experiment. Read when a session"
                " opens."
            ),
        )
    )
    experimental_minimal_harness_prompt: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: omit the harness's stock guidance block, the client"
            " surface wrapper, and packaged Vibe/CLI self-help plugins while"
            " keeping user, project, and client-supplied feature plugins intact."
            " Set by the vibe_cli_minimal_harness_prompt experiment. Read when a"
            " session opens."
        ),
    )
    experimental_enable_storage_usage: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: show Vibe's disk usage per session (/storage in the"
            " CLI, the Storage panel in Desktop) and warn when the disk is"
            " almost full."
        ),
    )
    enable_pr_monitoring: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Detect pull requests and merge requests a session or its"
            " subagents create or check out (gh pr create, gh pr checkout,"
            " glab mr create, glab mr checkout, or a GitHub/GitLab MCP or connector"
            " tool that creates one), and the one of the branch a session continues"
            " in a linked git worktree, including one it starts in or moves to;"
            " persist them as session artifacts,"
            " keep their status in sync with the provider, and expose them via"
            " the artifacts/ RPC namespace. Requires gh/glab (system-installed or"
            " bundled)."
        ),
    )
    experimental_enable_pr_auto_fix: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental: offer PR auto-fix in Vibe Desktop local sessions. While"
            " on, the user can turn auto-fix on for a session's GitHub pull"
            " request, and the session then wakes up on its own to fix a failed"
            " required check, a merge conflict or a trusted review comment."
            " Needs enable_pr_monitoring."
        ),
    )
    pr_auto_fix_new_prs: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Turn PR auto-fix on for each new GitHub pull request a Vibe Desktop"
            " local session creates, or whose branch it continues, in its own"
            " linked git worktree, unless another session already auto-fixes it."
            " Not for the PR of a worktree the session only started in or moved to."
            " Applied once per pull request; its own switch decides afterwards."
            " Needs experimental_enable_pr_auto_fix."
        ),
    )
    pr_archive_on_merge_new_prs: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Turn archive-after-merge on for the same new pull requests as"
            " pr_auto_fix_new_prs, independently of it."
            " Needs experimental_enable_pr_auto_fix."
        ),
    )
    pr_auto_merge_new_prs: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Turn auto-merge on at GitHub for the same new pull requests as"
            " pr_auto_fix_new_prs, independently of it. A draft waits until it"
            " is ready for review. GitHub decides: a repository that does not"
            " allow auto-merge keeps it off. Needs experimental_enable_pr_auto_fix."
        ),
    )
    wake_on_process_end: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Wake an idle Vibe Desktop local session when a background process"
            " its agent started completes or fails, so the agent can end its"
            " turn instead of waiting for the process. Needs"
            " enable_background_processes."
        ),
    )
    experimental_local_runtime_session_api: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "The app server drives local Sessions through the Session API."
            " Set to false, or set VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API"
            " to false, to call the local runtime directly instead. Read when a"
            " Session opens."
        ),
    )
    experimental_shared_app_server: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Experimental, not active yet: the interactive CLIs of one install"
            " share one app server instead of starting one each. Only your"
            " config.toml or your organization's config sets it, or, when neither"
            " does, the vibe_cli_shared_app_server rollout; the CLI picks up a"
            " change one launch late. For one launch,"
            " VIBE_EXPERIMENTAL_SHARED_APP_SERVER=1 or 0 wins over your"
            " config.toml, never over your organization's."
        ),
    )
    smart_approve_in_app_server: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Run the Smart Approve classifier in the app server instead of the"
            " local runtime. Set by the vibe_cli_smart_approve_app_server"
            " experiment. Read when a Session opens."
        ),
    )
    experimental_target_runtime: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Create new Sessions on the target runtime. Experimental: such a"
            " Session refuses capabilities it does not support yet (such as"
            " plugins, hooks, and MCP Apps). Only your user config (config.toml"
            " or config.d), your organization's config, or"
            " VIBE_EXPERIMENTAL_TARGET_RUNTIME sets it — or, when none of those"
            " does, the vibe_cli_target_runtime_migration GrowthBook rollout (a"
            " project config or agent profile is ignored, with a warning)."
        ),
    )

    # Tracing
    enable_otel: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Export OpenTelemetry traces for agent, model, and tool operations. "
            "Requires enable_telemetry to be enabled."
        ),
    )
    otel_endpoint: Annotated[str, WithReplaceMerge()] = Field(
        default="",
        description=(
            "Base URL of a custom OTLP/HTTP collector. Vibe appends /v1/traces. "
            "When empty, Vibe uses the configured Mistral telemetry endpoint."
        ),
    )
    otel_redaction: Annotated[OtelRedactionMode, WithReplaceMerge()] = Field(
        default=OtelRedactionMode.DEFAULT,
        description=(
            "Client-side span attribute redaction: default redacts sensitive "
            "values, strict redacts sensitive attributes, and none disables "
            "redaction."
        ),
    )
    console_base_url: Annotated[str, WithReplaceMerge()] = DEFAULT_CONSOLE_BASE_URL

    # Top-level scalars
    theme: Annotated[str, WithReplaceMerge()] = Field(
        default=DEFAULT_THEME,
        description=(
            "Color theme. 'auto' picks the light or dark theme to match the"
            " terminal background."
        ),
    )
    applied_migrations: Annotated[list[str], WithConcatMerge()] = Field(
        default_factory=list
    )
    disable_welcome_banner_animation: Annotated[bool, WithReplaceMerge()] = False
    disable_selection_animation: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description="Skip the light that sweeps across a selection when it is copied.",
    )
    cursor_blink: Annotated[bool, WithReplaceMerge()] = Field(
        default=True, description="Blink the input cursor. Disable for a steady cursor."
    )
    vim_keybindings: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description="Edit the prompt input with vim Normal and Insert modes.",
    )
    show_dangerous_directory_warning: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Warn at startup when Vibe runs in a risky folder such as the home "
            "directory."
        ),
    )
    autocopy_to_clipboard: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description="Copy selected text to the clipboard as soon as you select it.",
    )
    enable_mouse_capture: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Capture the mouse for scrolling, clicks and in-app selection. "
            "Disable to keep the terminal's native text selection."
        ),
    )
    enable_sticky_prompt: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Pin the prompt of the conversation section at the top of the "
            "transcript while scrolling; a click scrolls back to it."
        ),
    )
    enable_user_hints: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Show occasional tips about Vibe CLI shortcuts and commands while a "
            "turn runs."
        ),
    )
    collapse_turn_details: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Once a turn's final answer arrives, collapse its intermediate "
            "messages, reasoning and tool calls into one 'Worked for' group "
            "above the answer; a click on the group shows them."
        ),
    )
    enable_file_autocomplete: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Offer @ file mentions with repository file completion. Disable to "
            "skip building the file index and watching the filesystem for it."
        ),
    )
    file_watcher_for_autocomplete: Annotated[bool, WithReplaceMerge()] = True
    ask_confirmation_on_exit: Annotated[bool, WithReplaceMerge()] = Field(
        default=True, description="Ask for a second Ctrl+D before quitting."
    )
    displayed_workdir: Annotated[str, WithReplaceMerge()] = Field(
        default="",
        deprecated="Ignored by Unified execution; remove this setting from your config.",
        description="Deprecated: accepted for older configs, with no effect on Unified execution.",
    )
    context_warnings: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        deprecated="Ignored by Unified execution; remove this setting from your config.",
        description="Deprecated: accepted for older configs, with no effect on Unified execution.",
    )
    voice_mode_enabled: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description="Dictate prompts by voice: Vibe transcribes your speech into the input.",
    )
    narrator_enabled: Annotated[bool, WithReplaceMerge()] = False
    show_thinking_nodes: Annotated[bool, WithReplaceMerge()] = True
    show_subagent_status_list: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Show the subagent status list and read-only transcript views in the "
            "interactive prompt."
        ),
    )
    max_resident_sessions: Annotated[int, WithReplaceMerge()] = Field(
        default=16,
        ge=0,
        description=(
            "Maximum number of sessions an app server keeps open for clients"
            " that can reopen them. Beyond it, the least recently used idle"
            " session nobody views is released, and reopens when it is used"
            " again. A session that is busy, viewed or used in the last minute"
            " is kept, so more can stay open. 0 sets no limit. A changed value"
            " applies when a session is next opened or used."
        ),
    )
    worktree_limit: Annotated[int, WithReplaceMerge()] = Field(
        default=15,
        ge=0,
        le=100,
        description="Maximum number of recent managed worktrees kept locally.",
    )
    auto_worktree: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Unless the user asks to work in their checkout, agents that "
            "support worktrees enter a managed worktree before their first "
            "edit. Off, agents edit the checkout in place and enter a "
            "worktree only when the user asks for one."
        ),
    )
    worktree_copy_on_write: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "macOS and Linux: create managed worktrees of a trusted"
            " repository by cloning an idle template checkout with"
            " copy-on-write (APFS on macOS; Btrfs snapshots or reflink on"
            " Linux), which uses less disk and is faster on large"
            " repositories. Keeps one template checkout per repository under"
            " ~/.vibe/worktrees/.templates, and sets extensions.worktreeConfig"
            " in the repository's .git/config. Falls back to a normal checkout."
        ),
    )
    bypass_tool_permissions: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Run every tool call without asking for approval, like --auto-approve."
            " Has no effect when enable_auto_approve is off."
        ),
    )
    raise_on_compaction_failure: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        deprecated="Ignored by Unified execution; remove this setting from your config.",
        description="Deprecated: accepted for older configs, with no effect on Unified execution.",
    )
    enable_telemetry: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Send usage telemetry to Mistral. A project config or an agent profile"
            " can only turn it off."
        ),
    )
    system_prompt_id: Annotated[str, WithReplaceMerge()] = SystemPrompt.CLI
    # The system prompt's behavior, supplied at runtime by the GrowthBook layer.
    # When set, the Unified runtime uses it in place of the ``system_prompt_id``
    # variant's, unless a layer above GrowthBook chose ``system_prompt_id``.
    system_prompt_behavior: Annotated[str, WithReplaceMerge()] = ""
    # Per-model system prompt snippets supplied at runtime by the GrowthBook
    # layer, keyed by model alias, model name, or catalog alias. When an entry
    # matches the active model, the Unified runtime appends it at the end of
    # the behavior section (before the client surface block), unless a layer
    # above GrowthBook chose ``system_prompt_id``.
    model_system_prompts: Annotated[dict[str, str], WithReplaceMerge()] = Field(
        default_factory=dict
    )
    managed_shell_tools_enabled: Annotated[bool, WithReplaceMerge()] = False
    headless_keep_processes: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description="Leave local Unix background services running after a successful headless run.",
    )
    enable_background_processes: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Offer the agent background processes (tools.process in "
            "run_typescript). Off, commands only run to completion in the "
            "foreground."
        ),
    )
    enable_subagents: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "Offer the agent subagents (tools.subagent in run_typescript). Off, "
            "the agent works alone."
        ),
    )
    max_subagents: Annotated[int, WithReplaceMerge()] = Field(
        default=32,
        ge=1,
        description=(
            "Maximum number of subagents that can be alive at once; a spawn "
            "beyond this closes the subagent that has waited longest, and fails "
            "while none is waiting."
        ),
    )
    max_concurrent_subagents: Annotated[int, WithReplaceMerge()] = Field(
        default=32,
        ge=1,
        description=(
            "Maximum number of subagents running a turn at the same time; "
            "spawning or messaging beyond this fails until a subagent "
            "finishes its turn."
        ),
    )
    compaction_prompt_id: Annotated[str, WithReplaceMerge()] = Field(
        default="compact",
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    title_prompt_id: Annotated[str, WithReplaceMerge()] = UtilityPrompt.SESSION_TITLE
    include_commit_signature: Annotated[bool, WithReplaceMerge()] = True
    include_model_info: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    include_project_context: Annotated[bool, WithReplaceMerge()] = True
    include_prompt_detail: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    strict_config: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Refuse a config with settings Vibe does not use (unknown, retired, or"
            " without effect) instead of warning about them. For programmatic and"
            " headless runs; also VIBE_STRICT_CONFIG=1."
        ),
    )
    enable_update_checks: Annotated[bool, WithReplaceMerge()] = True
    enable_notifications: Annotated[bool, WithReplaceMerge()] = Field(
        default=True,
        description=(
            "When a turn ends or waits for your approval or answer while the"
            " terminal is in the background, ring the bell and mark the window"
            " title (Task Complete, Action Required). A terminal that shows Vibe's"
            " status itself, with experimental_enable_tab_status, shows it there"
            " instead."
        ),
    )
    keep_awake: Annotated[bool, WithReplaceMerge()] = Field(
        default=False,
        description=(
            "Keep the machine from idle-sleeping while a turn runs or waits for"
            " an approval or a question. The display can still sleep, and closing"
            " the lid still puts the machine to sleep. macOS (caffeinate), Linux"
            " (a systemd-inhibit idle lock) and Windows (SetThreadExecutionState)."
            " Vibe Desktop sessions follow Desktop's own setting instead."
        ),
    )
    experimental_enable_tab_status: Annotated[bool, WithReplaceMerge()] = True
    enable_system_trust_store: Annotated[bool, WithReplaceMerge()] = True
    client_cert: Annotated[str | None, WithReplaceMerge()] = Field(
        default=None,
        description=(
            "Absolute path (~ allowed) to a PEM client certificate presented to"
            " servers that require one (mTLS): model providers, MCP servers and"
            " Mistral services. May also hold the private key."
        ),
    )
    client_key: Annotated[str | None, WithReplaceMerge()] = Field(
        default=None,
        description=(
            "Absolute path (~ allowed) to the PEM private key of client_cert,"
            " when client_cert does not hold it."
        ),
    )
    client_key_passphrase: Annotated[str | None, WithReplaceMerge()] = Field(
        default=None,
        description=(
            "Passphrase of an encrypted client_key. Prefer the"
            " VIBE_CLIENT_KEY_PASSPHRASE environment variable to writing it in"
            " a file."
        ),
    )
    api_timeout: Annotated[
        float, WithReplaceMerge(), BeforeValidator(refuse_bool_seconds)
    ] = Field(
        default=DEFAULT_API_TIMEOUT, gt=0, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False
    )
    api_retry_max_elapsed_time: Annotated[
        float, WithReplaceMerge(), BeforeValidator(refuse_bool_seconds)
    ] = Field(
        default=DEFAULT_API_RETRY_MAX_ELAPSED_TIME,
        ge=0,
        le=MAX_TIMEOUT_SECONDS,
        allow_inf_nan=False,
    )
    max_goal_token_budget: Annotated[int | None, WithReplaceMerge()] = Field(
        default=None,
        gt=0,
        description=(
            "Highest token budget a /goal may set; a goal set without a budget "
            "gets this one. Unset allows any budget, and a goal without a budget."
        ),
    )
    api_stream_idle_timeout: Annotated[
        float, WithReplaceMerge(), BeforeValidator(refuse_bool_seconds)
    ] = Field(
        default=DEFAULT_API_STREAM_IDLE_TIMEOUT,
        ge=0,
        le=MAX_TIMEOUT_SECONDS,
        allow_inf_nan=False,
        description=(
            "Seconds of silence after the model starts answering before the "
            "response counts as stalled and is retried once. 0 allows the same "
            "silence as before the first output (api_timeout). Unified harness only."
        ),
    )
    agent_max_output_tokens: Annotated[int, WithReplaceMerge()] = Field(
        default=0,
        ge=0,
        description=(
            "Output token cap sent as max_tokens on every agent and subagent "
            "request, whatever the provider, held to the model's max output and "
            "to the room the context window leaves above the compaction "
            "threshold. 0 sends a cap only where the provider requires one: the "
            "model's max_output_tokens. Unified harness only."
        ),
    )
    compaction_max_output_tokens: Annotated[int, WithReplaceMerge()] = Field(
        default=0,
        ge=0,
        description=(
            "Output token cap sent as max_tokens on every compaction request, "
            "whatever the provider, held to the compaction model's max output and "
            "to the room its context window leaves above the compaction "
            "threshold. 0 sends a cap only where the provider requires one: the "
            "compaction model's max_output_tokens. Unified harness only."
        ),
    )
    compaction_reasoning_limit_tokens: Annotated[int, WithReplaceMerge()] = Field(
        default=DEFAULT_COMPACTION_REASONING_LIMIT_TOKENS,
        ge=0,
        description=(
            "Approximate reasoning tokens after which the first compaction "
            "request is stopped, as if cut off at its output limit, and the "
            "summary is asked for once more, briefly, without tools and with "
            "reasoning off or at its lowest level. Reasoning is no longer "
            "watched once the answer starts. 0 disables the limit. Unified "
            "harness only."
        ),
    )
    output_limit_retries: Annotated[int, WithReplaceMerge()] = Field(
        default=DEFAULT_OUTPUT_LIMIT_RETRIES,
        ge=0,
        description=(
            "Answers cut off at the output token limit that a turn discards and "
            "asks again for, with feedback asking for a shorter response. 0 ends "
            "the turn on the first cut-off answer. Unified harness only."
        ),
    )
    api_connect_timeout: Annotated[float, WithReplaceMerge()] = Field(
        default=10.0,
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    api_write_timeout: Annotated[float, WithReplaceMerge()] = Field(
        default=30.0,
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    api_pool_timeout: Annotated[float, WithReplaceMerge()] = Field(
        default=10.0,
        deprecated="No longer used; remove this setting from your config.",
        description="Retired: accepted for older configs, with no effect.",
    )
    vibe_base_url: Annotated[str, WithReplaceMerge()] = DEFAULT_VIBE_BASE_URL
    vibe_code_sessions_base_url: Annotated[str, WithReplaceMerge()] = (
        "https://chat.mistral.ai"
    )
    log_level: Annotated[
        str | None, WithReplaceMerge(), BeforeValidator(_normalize_log_level)
    ] = None

    # Nested configs: a bag of independent settings, so a layer overrides only
    # the keys it names. Shallow rather than deep on purpose -- these are flat
    # scalars today, and deep merging would silently extend per-key merging to
    # the first dict-valued setting anyone adds, where a user could then shadow
    # an inherited key but never remove it.
    project_context: Annotated[ProjectContextConfig, WithShallowMerge()] = Field(
        default_factory=ProjectContextConfig
    )
    session_logging: Annotated[SessionLoggingConfig, WithShallowMerge()] = Field(
        default_factory=SessionLoggingConfig
    )
    experiments: Annotated[ExperimentsConfig, WithShallowMerge()] = Field(
        default_factory=ExperimentsConfig
    )

    def resolve_default_model_alias(self) -> str:
        # When every model is locked, one of them is the default anyway: its
        # turn is refused with the upsell, where no default fails the config.
        available = self.runnable_models() or self.available_models()
        if self.catalog_default_model in available:
            return self.catalog_default_model
        if self.catalog_recommended_model in available:
            return self.catalog_recommended_model
        if DEFAULT_ACTIVE_MODEL_CONFIG.alias in available or not available:
            # If there are no available models, fallback to default
            return DEFAULT_ACTIVE_MODEL_CONFIG.alias
        return next(iter(available))

    def _matches_allowed(
        self, model: ModelConfig, patterns: list[str] | None = None
    ) -> bool:
        patterns = self.allowed_models if patterns is None else patterns
        if name_matches(model.name, patterns):
            return True
        # Catalog aliases match too: a retired built-in's names (e.g. its wire
        # name) are published as aliases of the catalog model replacing it, so
        # an allowlist written against the built-in keeps matching.
        return any(
            name_matches(alias, patterns)
            for alias in self.catalog_model_aliases.get(model.alias, [])
        )

    def available_models(self) -> dict[str, ModelConfig]:
        if not self.allowed_models:
            return self.models
        allowed = {
            alias: model
            for alias, model in self.models.items()
            if self._matches_allowed(model)
        }
        if self.origin_of("allowed_models") in ENFORCED_LAYERS:
            # An administrator's policy must fail closed: an invalid policy must
            # not allow a user-configured model to run.
            return allowed
        # A filter that matches nothing in a non-enforced config degrades to
        # "allow all" rather than bricking model selection; the mismatch already
        # surfaces as a warning.
        return allowed or self.models

    def runnable_models(self) -> dict[str, ModelConfig]:
        """The available models the user's plan can run: those Vibe may pick on
        its own. A locked model (``ModelConfig.requires``) runs only when the
        user picks it, and then its turn is refused.
        """
        return {
            alias: model
            for alias, model in self.available_models().items()
            if model.requires is None
        }

    def tls_client_certificate(self) -> ClientCertificate | None:
        """The client certificate outbound TLS presents (mTLS), if any."""
        if not self.client_cert:
            return None
        return ClientCertificate(
            cert_file=str(Path(self.client_cert).expanduser()),
            key_file=str(Path(self.client_key).expanduser())
            if self.client_key
            else None,
            key_password=self.client_key_passphrase or None,
        )

    def get_active_model(self) -> ModelConfig:
        if self.active_model and self.active_model not in self.models:
            raise ValueError(
                f"Active model '{self.active_model}' not found in configuration."
            )
        # An allowlist-excluded pin never runs: fall back to the default allowed model.
        available = self.available_models()
        alias = (
            self.active_model
            if self.active_model in available
            else self.resolve_default_model_alias()
        )
        if model := available.get(alias):
            return model
        raise ValueError(
            f"Active model '{self.active_model}' not found in configuration."
        )

    def get_provider_for_model(self, model: ModelConfig) -> ProviderConfig:
        if provider := next(
            (p for p in self.providers if p.name == model.provider), None
        ):
            return provider
        raise ValueError(
            f"Provider '{model.provider}' for model '{model.name}' not found in configuration."
        )

    def get_compaction_model(self) -> ModelConfig:
        if self.compaction_model is not None and self._shares_active_provider(
            self.compaction_model
        ):
            return self.compaction_model
        return self.get_active_model()

    def _shares_active_provider(self, model: ModelConfig) -> bool:
        # Compaction rides the active model's connection, so a model on another
        # provider would be sent to the wrong endpoint.
        try:
            active_provider = self.get_provider_for_model(self.get_active_model())
        except ValueError:
            return True
        return model.provider == active_provider.name

    def get_vision_fallback_model(self) -> ModelConfig | None:
        try:
            active = self.get_active_model()
        except ValueError:
            return self.vision_model
        # Describing an image the model is about to receive anyway only loses
        # detail.
        if active.supports_images:
            return None
        if self.vision_model is not None:
            return self.vision_model
        # Same provider means same key and same endpoint, so a blind model
        # picks up vision with no config and no image leaves where the session
        # was already talking. Crossing providers stays the user's call.
        return next(
            (
                model
                for model in self.runnable_models().values()
                if model.supports_images and model.provider == active.provider
            ),
            None,
        )

    def get_utility_model(self, feature: UtilityFeature) -> ModelConfig | None:
        """The model configured for ``feature``; None means automatic selection.

        A model aliased ``active`` wins over the active-model selector.
        """
        alias = self.utility_models.alias_for(feature)
        if not alias:
            return None
        available = self.available_models()
        if alias in available:
            return available[alias]
        if alias == ACTIVE_MODEL_SELECTOR and alias not in self.models:
            return self.get_active_model()
        return None

    def connectors_by_name(self) -> dict[str, ConnectorConfig]:
        return {c.name: c for c in self.connectors}

    def get_active_provider(self) -> ProviderConfig:
        return self.get_provider_for_model(self.get_active_model())

    def require_active_provider_api_key(self) -> None:
        try:
            provider = self.get_active_provider()
        except ValueError:
            return
        if provider.uses_credential_command or (
            provider.uses_bedrock and not provider.api_key_env_var
        ):
            # The command runs, or the AWS variables are read, at the first
            # model call, which reports what is missing.
            return
        api_key_env = provider.api_key_env_var
        if not api_key_env:
            return
        from vibe.utils.api_keys import (
            has_provider_credential,
            keyring_read_problem,
            provider_uses_cli_oidc,
        )

        if provider_uses_cli_oidc(provider):
            # Defensive parity for direct callers of this public method:
            # ``app_server._runtime._require_active_provider_credential`` handles
            # ``uses_mistral_connection`` providers ahead of calling here.
            from vibe.setup.auth.auth_state import require_cli_oidc_tokens

            require_cli_oidc_tokens(provider, api_key_env)
            return
        if not has_provider_credential(provider):
            raise MissingAPIKeyError(
                api_key_env,
                provider.name,
                keyring_error=keyring_read_problem(api_key_env),
            )

    def get_mistral_provider(self) -> ProviderConfig | None:
        try:
            active_provider = self.get_active_provider()
            if active_provider.backend == Backend.MISTRAL:
                return active_provider
        except ValueError:
            pass
        return next((p for p in self.providers if p.backend == Backend.MISTRAL), None)

    def resolve_mistral_api_key(self) -> str:
        provider = self.get_mistral_provider()
        if provider is None:
            return ""
        return resolve_api_key(provider.api_key_env_var) or ""

    def is_active_model_mistral(self) -> bool:
        try:
            return self.get_active_provider().backend == Backend.MISTRAL
        except ValueError:
            return False

    def get_active_transcribe_model(self) -> TranscribeModelConfig:
        if model := next(
            (
                m
                for m in self.transcribe_models
                if m.alias == self.active_transcribe_model
            ),
            None,
        ):
            return model
        raise ValueError(
            f"Active transcribe model '{self.active_transcribe_model}' not found in configuration."
        )

    def get_transcribe_provider_for_model(
        self, model: TranscribeModelConfig
    ) -> TranscribeProviderConfig:
        if provider := next(
            (p for p in self.transcribe_providers if p.name == model.provider), None
        ):
            return self._on_mistral_server(
                provider, DEFAULT_TRANSCRIBE_PROVIDERS, transcription_server
            )
        raise ValueError(
            f"Transcribe provider '{model.provider}' for transcribe model '{model.name}' not found in configuration."
        )

    def get_active_tts_model(self) -> TTSModelConfig:
        if model := next(
            (m for m in self.tts_models if m.alias == self.active_tts_model), None
        ):
            return model
        raise ValueError(
            f"Active TTS model '{self.active_tts_model}' not found in configuration."
        )

    def get_tts_provider_for_model(self, model: TTSModelConfig) -> TTSProviderConfig:
        if provider := next(
            (p for p in self.tts_providers if p.name == model.provider), None
        ):
            return self._on_mistral_server(
                provider, DEFAULT_TTS_PROVIDERS, speech_server
            )
        raise ValueError(
            f"TTS provider '{model.provider}' for TTS model '{model.name}' not found in configuration."
        )

    def _on_mistral_server[P: (TranscribeProviderConfig, TTSProviderConfig)](
        self, provider: P, defaults: list[P], server_for: Callable[[str], str | None]
    ) -> P:
        # A voice provider on its built-in address follows the Mistral
        # provider's server, so a self-hosted or private-cloud deployment does
        # not send audio to api.mistral.ai. Compared by value, not by layer:
        # configs from before July 2026 hold the built-in entries Vibe wrote
        # there, and a layer adding another provider must not stop this one.
        # A provider given another address keeps it. On the Mistral server it
        # authenticates as the Mistral provider does: same key variable.
        built_in = next((p for p in defaults if p.name == provider.name), None)
        if built_in is None or provider.api_base != built_in.api_base:
            return provider
        mistral = self.get_mistral_provider()
        if mistral is None or (server := server_for(mistral.api_base)) is None:
            return provider
        return provider.model_copy(
            update={"api_base": server, "api_key_env_var": mistral.api_key_env_var}
        )

    @property
    def system_prompt(self) -> str:
        return load_system_prompt(self.system_prompt_id)

    @property
    def title_prompt(self) -> str:
        return load_prompt(
            self.title_prompt_id,
            setting_name="title_prompt_id",
            builtins={"session_title": UtilityPrompt.SESSION_TITLE.path},
        )

    _refuse_zero_threshold = field_validator("auto_compact_threshold", mode="before")(
        refuse_zero_auto_compact_threshold
    )

    @model_validator(mode="after")
    def _leave_out_models_without_provider(self) -> VibeConfigSchema:
        # Such a model cannot run, and a pin on it would stop every session from
        # starting: leave it out like a missing model until its provider
        # returns. Runs before the validators that read the models.
        names = {provider.name for provider in self.providers}
        unconfigured = {
            alias: model.provider
            for alias, model in self.models.items()
            if model.provider not in names
        }
        # With every model left out the config has nothing to run and fails to
        # load; keeping them fails only the session that picks one.
        if not unconfigured or len(unconfigured) == len(self.models):
            return self
        # Logged once per process by whoever reads the missing-model notices:
        # every config build repeats them.
        self._missing_model_warnings.extend(
            f"Model '{alias}' left out: provider '{provider}' is not configured"
            for alias, provider in unconfigured.items()
        )
        models = {
            alias: model
            for alias, model in self.models.items()
            if alias not in unconfigured
        }
        object.__setattr__(self, "models", models)
        object.__setattr__(self, "_unconfigured_providers", unconfigured)
        return self

    @model_validator(mode="after")
    def _apply_auto_compact_threshold(self) -> VibeConfigSchema:
        # A model without its own threshold takes the global one. With neither,
        # the threshold stays unset and the session derives it from the model's
        # context window; a threshold outside its window's range fails there.
        threshold = self.auto_compact_threshold
        if threshold is None:
            return self
        models = {
            alias: model
            if model.auto_compact_threshold is not None
            else model.model_copy(update={"auto_compact_threshold": threshold})
            for alias, model in self.models.items()
        }
        object.__setattr__(self, "models", models)
        return self

    @model_validator(mode="after")
    def _resolve_model_aliases(self) -> VibeConfigSchema:
        index = build_alias_index(
            {
                model_id: aliases
                for model_id, aliases in self.catalog_model_aliases.items()
                if model_id in self.models
            },
            # A model left out for its provider still holds its name: a pin on
            # it gets the missing-provider notice, not a catalog model's alias.
            set(self.models) | set(self._unconfigured_providers),
        )
        for alias, reason in index.dropped.items():
            warn_ignored_alias(alias, reason)
        object.__setattr__(self, "_alias_targets", index.targets)
        if target := index.targets.get(self.active_model):
            object.__setattr__(self, "active_model", target)
        utility = {
            feature.value: index.targets[alias]
            for feature, alias in self.utility_models.configured()
            if alias in index.targets
        }
        if utility:
            object.__setattr__(
                self, "utility_models", self.utility_models.model_copy(update=utility)
            )
        return self

    @model_validator(mode="after")
    def _apply_active_model_fallback(self) -> VibeConfigSchema:
        # The empty string is the "unpinned/default" sentinel: it is always valid
        # and resolves to a configured model at read time (get_active_model).
        if self.active_model and self.active_model not in self.models:
            unknown = self.active_model
            fallback = self.resolve_default_model_alias()
            fallback_model = self.models.get(fallback)
            label = fallback_model.display_name if fallback_model else None
            # States what was observed, never a cause: a retired catalog model,
            # an unreachable catalog and a typo all look the same from here. A
            # missing provider is the one cause known for sure.
            provider = self._unconfigured_providers.get(unknown)
            cause = f": provider '{provider}' is not configured" if provider else ""
            message = (
                f"Model '{unknown}' is not available{cause} — running "
                f"'{label or fallback}'. Pick another model to stop this notice."
            )
            self._validation_warnings.append(message)
            self._missing_model_warnings.append(message)
            object.__setattr__(self, "_missing_pin", unknown)
            object.__setattr__(self, "active_model", UNPINNED_ACTIVE_MODEL)
        return self

    @model_validator(mode="after")
    def _warn_unlisted_thinking(self) -> VibeConfigSchema:
        # The provider still judges the word; the warning flags a likely typo,
        # and the pickers offer the level beside the model's own to move off it.
        for model in self.models.values():
            if not model.thinking_is_set:
                continue
            # Like the harness: a standard word in any case, a model's own as written.
            written = model.thinking.strip()
            if written.lower() in THINKING_LEVELS or written in model.thinking_levels:
                continue
            if self._mistral_sdk_drops_thinking(model):
                continue
            message = (
                f"Model '{model.alias}': thinking {model.thinking!r} is neither a "
                f"standard level ({', '.join(THINKING_LEVELS)}) nor in its "
                f"thinking_levels ({', '.join(model.thinking_levels)}); the "
                "provider may refuse it. Pick another thinking level."
            )
            logger.warning("%s", message)
            self._validation_warnings.append(message)
        return self

    def _mistral_sdk_drops_thinking(self, model: ModelConfig) -> bool:
        if not model.thinking_is_set:
            return False
        written = model.thinking.strip()
        if written.lower() in THINKING_LEVELS or written in _mistral_efforts():
            return False
        return any(
            provider.name == model.provider and provider.backend == Backend.MISTRAL
            for provider in self.providers
        )

    @model_validator(mode="after")
    def _warn_thinking_the_mistral_sdk_drops(self) -> VibeConfigSchema:
        for model in self.models.values():
            if not self._mistral_sdk_drops_thinking(model):
                continue
            message = (
                f"Model '{model.alias}': the Mistral client cannot send thinking "
                f"{model.thinking!r}, so its requests go without a thinking level "
                f"(it sends {', '.join(_mistral_thinking_levels())}). Pick another "
                "thinking level."
            )
            logger.warning("%s", message)
            self._validation_warnings.append(message)
        return self

    @model_validator(mode="after")
    def _warn_unusable_client_certificate(self) -> VibeConfigSchema:
        messages: list[str] = []
        if not self.client_cert and (self.client_key or self.client_key_passphrase):
            messages.append(
                "client_key or client_key_passphrase is set without client_cert,"
                " so no client certificate is presented. Set client_cert too."
            )
        messages.extend(
            f"{name} is a relative path, which resolves against the folder Vibe"
            " was started from, not the config file. Use an absolute path."
            for name, path in (
                ("client_cert", self.client_cert),
                ("client_key", self.client_key),
            )
            if path and not Path(path).expanduser().is_absolute()
        )
        for message in messages:
            logger.warning("%s", message)
            self._validation_warnings.append(message)
        return self

    def _warn_unmatched_allowed_models(self) -> None:
        # An admin allowlist may name models a user has not defined: only a
        # user's own unmatched entry is likely a typo worth a notice.
        from_admin = self.origin_of("allowed_models") in ENFORCED_LAYERS
        for pattern in self.allowed_models:
            if not (pattern or "").strip():
                continue
            if any(
                self._matches_allowed(model, [pattern])
                for model in self.models.values()
            ):
                continue
            message = (
                f"Allowed model '{pattern}' matches none of your configured models."
            )
            if from_admin:
                logger.debug("%s", message)
                continue
            logger.warning("%s", message)
            self._validation_warnings.append(message)

    @model_validator(mode="after")
    def _warn_disallowed_active_model(self) -> VibeConfigSchema:
        if not self.active_model or self.active_model in self.available_models():
            return self
        fallback = self.resolve_default_model_alias()
        logger.warning(
            "Active model '%s' is excluded by allowed_models; "
            "falling back to default model '%s'.",
            self.active_model,
            fallback,
        )
        self._validation_warnings.append(
            f"Active model '{self.active_model}' is excluded by allowed_models "
            f"— falling back to default model '{fallback}'."
        )
        return self

    @model_validator(mode="before")
    @classmethod
    def _read_policy_default_agent(cls, data: Any) -> Any:
        return _with_policy_default(data) if isinstance(data, dict) else data

    @model_validator(mode="after")
    def _warn_removed_default_agent(self) -> VibeConfigSchema:
        if self.default_agent in RETIRED_BUILTIN_AGENTS:
            self._validation_warnings.append(
                f"Default agent '{self.default_agent}' is no longer built in — "
                f"sessions start on the '{BuiltinAgentName.DEFAULT}' agent unless a "
                f"custom agent is named '{self.default_agent}'."
            )
            return self
        if (replacement := REMOVED_BUILTIN_AGENTS.get(self.default_agent)) is None:
            return self
        self._validation_warnings.append(
            f"Default agent '{self.default_agent}' is no longer built in — sessions "
            f"start on the '{replacement}' policy unless a custom agent is named "
            f"'{self.default_agent}'. Set default_approval_policy instead."
        )
        return self

    @model_validator(mode="after")
    def _warn_unknown_utility_models(self) -> VibeConfigSchema:
        # Mirrors get_utility_model without resolving the active model, which
        # can raise under a fail-closed allowlist and would fail config loading.
        available = self.available_models()
        for feature, alias in self.utility_models.configured():
            if alias in available:
                continue
            if alias == ACTIVE_MODEL_SELECTOR and alias not in self.models:
                continue
            reason = (
                "is excluded by allowed_models"
                if alias in self.models
                else "is not one of your configured models"
            )
            logger.warning(
                "Utility model '%s' for '%s' %s; "
                "that feature falls back to automatic model selection.",
                alias,
                feature.value,
                reason,
            )
            self._validation_warnings.append(
                f"Utility model '{alias}' for '{feature.value}' {reason} — that "
                "feature falls back to automatic model selection."
            )
        return self

    @model_validator(mode="after")
    def _warn_cross_provider_compaction_model(self) -> VibeConfigSchema:
        if self.compaction_model is None:
            return self

        compaction_provider = self.get_provider_for_model(self.compaction_model)
        if self._shares_active_provider(self.compaction_model):
            return self
        active_model = self.get_active_model()
        logger.warning(
            "Compaction model '%s' uses provider '%s' but active model '%s' uses "
            "provider '%s'; compacting with the active model instead.",
            self.compaction_model.alias,
            compaction_provider.name,
            active_model.alias,
            active_model.provider,
        )
        self._validation_warnings.append(
            f"Compaction model '{self.compaction_model.alias}' uses provider "
            f"'{compaction_provider.name}', not the active model's "
            f"'{active_model.provider}' — compacting with '{active_model.alias}' "
            "instead."
        )
        return self

    @model_validator(mode="after")
    def _check_vision_model(self) -> VibeConfigSchema:
        if self.vision_model is None:
            return self
        if not self.vision_model.supports_images:
            raise ValueError(
                f"Vision model '{self.vision_model.alias}' must set "
                "supports_images = true."
            )
        # Deliberately no same-provider check, unlike `compaction_model`:
        # crossing providers is the whole point of setting this, and the
        # description is a standalone completion on its own backend.
        self.get_provider_for_model(self.vision_model)
        return self

    @model_validator(mode="after")
    def _check_system_prompt(self) -> VibeConfigSchema:
        _ = self.system_prompt
        return self

    @model_validator(mode="after")
    def _check_title_prompt(self) -> VibeConfigSchema:
        _ = self.title_prompt
        return self


def outside_workdir_denied(config: VibeConfigSchema) -> bool:
    """Whether outside-workdir access is refused globally or for any tool."""
    return config.outside_workdir is OutsideWorkdirPolicy.DENY or any(
        tool.get("outside_workdir") == OutsideWorkdirPolicy.DENY
        for tool in config.tools.values()
    )


def sandbox_feature_enabled(config: VibeConfigSchema) -> bool:
    """Whether shell commands run in the OS sandbox: its flag and ``[sandbox]`` are on."""
    return config.experimental_enable_sandbox and config.sandbox.enabled


def hidden_config_keys(config: VibeConfigSchema | None) -> frozenset[str]:
    """The flag-gated settings users do not see; ``None`` (sessionless) hides them all."""
    if config is not None and config.experimental_enable_sandbox:
        return VIBE_BOT_KEYS
    return VIBE_BOT_KEYS | SANDBOX_KEYS


def create_default_config() -> dict[str, Any]:
    from vibe.core.tools.manager import discover_tool_defaults

    config_dict = VibeConfigSchema.model_construct().model_dump(
        mode="json", exclude_none=True, exclude=set(SANDBOX_KEYS)
    )
    if isinstance(config_dict.get("models"), dict):
        config_dict["models"] = serialize_model_configs(config_dict["models"])
    if tool_defaults := discover_tool_defaults():
        config_dict["tools"] = tool_defaults
    return config_dict


def _with_policy_default(data: dict[str, Any]) -> dict[str, Any]:
    """Read a ``default_agent`` naming an approval policy as that layer's
    ``default_approval_policy``, as it meant before agents and policies split.

    Done per layer, before the merge, so the policy keeps the precedence and
    the origin of the layer that set it: an experiment's default stays below
    the user's own.
    """
    name = data.get("default_agent")
    if not isinstance(name, str):
        return data
    if name not in BUILTIN_APPROVAL_POLICIES:
        return data
    moved = {key: value for key, value in data.items() if key != "default_agent"}
    moved.setdefault("default_approval_policy", name)
    return moved
