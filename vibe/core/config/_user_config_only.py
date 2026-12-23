"""Settings restricted to specific config layers; the merge drops them from disallowed layers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

SHARED_APP_SERVER_KEY: Final = "experimental_shared_app_server"
# Decides who is offered the OS sandbox; a repository must not opt a user in.
SANDBOX_FLAG_KEY: Final = "experimental_enable_sandbox"
TARGET_RUNTIME_KEY: Final = "experimental_target_runtime"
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
# Target runtime is read per session rather than cached across CLI launches, so environment and runtime overrides may set it.
TARGET_RUNTIME_ALLOWED_LAYERS: frozenset[str] = USER_CONFIG_ONLY_LAYERS | frozenset({
    "environment",
    "overrides",
})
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


ALLOWED_LAYERS_BY_KEY: Mapping[str, _KeyRestriction] = {
    **{
        key: _KeyRestriction(USER_CONFIG_ONLY_LAYERS, _USER_OR_ORG_SOURCES)
        for key in USER_CONFIG_ONLY_KEYS
    },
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
    """Whether ``key`` is dropped by the merge when set in ``layer_name``."""
    restriction = ALLOWED_LAYERS_BY_KEY.get(key)
    return restriction is not None and layer_name not in restriction.allowed_layers


def _ignored_warning(label: str, key: str) -> str:
    allowed_sources = ALLOWED_LAYERS_BY_KEY[key].allowed_sources
    return (
        f"{label} sets {key}, which Vibe ignores there:"
        f" only {allowed_sources} can set it."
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
        if is_key_dropped_in_layer(key, layer_name)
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
                is_key_dropped_in_layer(key, name)
                for key in _RESTRICTED_KEYS
                if key in data
            )
            else {
                key: value
                for key, value in data.items()
                if not is_key_dropped_in_layer(key, name)
            },
        )
        for name, data in layers
    ]
