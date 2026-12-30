"""Settings restricted to specific config layers; the merge drops them from disallowed layers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from pydantic import TypeAdapter, ValidationError

_BOOL = TypeAdapter(bool)

SHARED_APP_SERVER_KEY: Final = "experimental_shared_app_server"
# Decides who is offered the OS sandbox; a repository must not opt a user in.
SANDBOX_FLAG_KEY: Final = "experimental_enable_sandbox"
TARGET_RUNTIME_KEY: Final = "experimental_target_runtime"
# Endpoints that receive Mistral credentials (API key / OIDC token); a repository
# or agent profile must never redirect them to an attacker-controlled host.
CREDENTIAL_BASE_URL_KEYS: frozenset[str] = frozenset({
    "vibe_base_url",
    "console_base_url",
    "vibe_code_sessions_base_url",
})
USER_CONFIG_ONLY_KEYS: frozenset[str] = frozenset({
    SHARED_APP_SERVER_KEY,
    SANDBOX_FLAG_KEY,
})
# The only layers whose value the merge keeps. GrowthBook sits below the user's config and only ever turns a key on.
# Not the environment: the CLI caches the reported shared-app-server value, so one launch's VIBE_EXPERIMENTAL_SHARED_APP_SERVER must not stick.
USER_CONFIG_ONLY_LAYERS: frozenset[str] = frozenset({
    "default",
    "growthbook",
    "user-fragments-toml",
    "user-toml",
    "user-supplied",
    "managed-toml",
    "admin",
})
# Layers the operator or org controls (not a repository's .vibe/config.toml or an agent profile).
OPERATOR_ALLOWED_LAYERS: frozenset[str] = USER_CONFIG_ONLY_LAYERS | frozenset({
    "environment",
    "overrides",
})
# Target runtime is read per session rather than cached across CLI launches, so environment and runtime overrides may set it.
TARGET_RUNTIME_ALLOWED_LAYERS: frozenset[str] = OPERATOR_ALLOWED_LAYERS
_USER_OR_ORG_SOURCES: Final = (
    "your user config (config.toml or config.d) or your organization's config"
)
_TARGET_RUNTIME_SOURCES: Final = (
    "your user config (config.toml or config.d), your organization's config,"
    " or VIBE_EXPERIMENTAL_TARGET_RUNTIME"
)


class _KeyRestriction(NamedTuple):
    allowed_layers: frozenset[str]
    allowed_sources: str
    # When True, disallowed layers may still turn a boolean key off (False),
    # matching ``_telemetry_off_only``, while truthy values are dropped.
    allow_false: bool = False


ALLOWED_LAYERS_BY_KEY: Mapping[str, _KeyRestriction] = {
    **{
        key: _KeyRestriction(USER_CONFIG_ONLY_LAYERS, _USER_OR_ORG_SOURCES)
        for key in USER_CONFIG_ONLY_KEYS
    },
    # Credential-routing base URLs: a project or agent profile must not redirect API keys.
    **{
        key: _KeyRestriction(
            OPERATOR_ALLOWED_LAYERS, f"{_USER_OR_ORG_SOURCES}, or VIBE_{key.upper()}"
        )
        for key in CREDENTIAL_BASE_URL_KEYS
    },
    # Global tool-approval bypasses: a project or agent profile must not silently disable prompts.
    "bypass_tool_permissions": _KeyRestriction(
        OPERATOR_ALLOWED_LAYERS | {"approval-policy"},
        f"{_USER_OR_ORG_SOURCES}, VIBE_BYPASS_TOOL_PERMISSIONS, or an approval policy",
    ),
    # Default approval policy: a project or agent profile must not select auto-approve
    # (or loosen the user's approval policy) without explicit user/org opt-in.
    "default_approval_policy": _KeyRestriction(
        OPERATOR_ALLOWED_LAYERS,
        f"{_USER_OR_ORG_SOURCES}, or VIBE_DEFAULT_APPROVAL_POLICY",
    ),
    # A project may turn auto-approve off (false), never back on over a user's opt-out.
    "enable_auto_approve": _KeyRestriction(
        OPERATOR_ALLOWED_LAYERS,
        f"{_USER_OR_ORG_SOURCES}, or VIBE_ENABLE_AUTO_APPROVE",
        allow_false=True,
    ),
    # A project or agent profile cannot opt a user back into persistent processes.
    "headless_keep_processes": _KeyRestriction(
        USER_CONFIG_ONLY_LAYERS | {"environment"},
        f"{_USER_OR_ORG_SOURCES}, or VIBE_HEADLESS_KEEP_PROCESSES",
    ),
    TARGET_RUNTIME_KEY: _KeyRestriction(
        TARGET_RUNTIME_ALLOWED_LAYERS, _TARGET_RUNTIME_SOURCES
    ),
}
_RESTRICTED_KEYS: frozenset[str] = frozenset(ALLOWED_LAYERS_BY_KEY)
# Layers a person writes that may not set them, with how a warning names them.
_WARNED_LAYERS: Mapping[str, str] = {
    "project-toml": "The project's .vibe/config.toml",
    "agent-profile": "The active agent profile",
}


def is_key_dropped_in_layer(key: str, layer_name: str) -> bool:
    """Whether ``key`` is unconditionally dropped by the merge when set in ``layer_name``."""
    restriction = ALLOWED_LAYERS_BY_KEY.get(key)
    return (
        restriction is not None
        and not restriction.allow_false
        and layer_name not in restriction.allowed_layers
    )


def is_key_value_dropped_in_layer(key: str, layer_name: str, value: Any) -> bool:
    """Whether ``(key, value)`` is dropped by the merge when set in ``layer_name``."""
    restriction = ALLOWED_LAYERS_BY_KEY.get(key)
    if restriction is None or layer_name in restriction.allowed_layers:
        return False
    if not restriction.allow_false:
        return True
    try:
        return _BOOL.validate_python(value)
    except ValidationError:
        return False


def _ignored_warning(label: str, key: str) -> str:
    restriction = ALLOWED_LAYERS_BY_KEY[key]
    if restriction.allow_false:
        return (
            f"{label} sets {key} = true, which Vibe ignores there:"
            f" only {restriction.allowed_sources} can turn it on."
        )
    return (
        f"{label} sets {key}, which Vibe ignores there:"
        f" only {restriction.allowed_sources} can set it."
    )


def ignored_user_config_only_warnings(
    layer_name: str, data: Mapping[str, Any]
) -> list[str]:
    """The notices for a user-written layer whose values the merge drops."""
    label = _WARNED_LAYERS.get(layer_name)
    if label is None:
        return []
    return [
        _ignored_warning(label, key)
        for key in sorted(_RESTRICTED_KEYS & data.keys())
        if is_key_value_dropped_in_layer(key, layer_name, data[key])
    ]


def without_user_config_only_keys_elsewhere(
    layers: Sequence[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """``layers`` without restricted keys in any layer not allowed to set them."""
    return [
        (
            name,
            data
            if not any(
                is_key_value_dropped_in_layer(key, name, data[key])
                for key in _RESTRICTED_KEYS
                if key in data
            )
            else {
                key: value
                for key, value in data.items()
                if not is_key_value_dropped_in_layer(key, name, value)
            },
        )
        for name, data in layers
    ]
