"""Settings only the organization's config, the user's own config or GrowthBook may set; the merge drops these keys from every other layer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

SHARED_APP_SERVER_KEY: Final = "experimental_shared_app_server"
# Decides who is offered the OS sandbox; a repository must not opt a user in.
SANDBOX_FLAG_KEY: Final = "experimental_enable_sandbox"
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
# Layers a person writes that may not set them, with how a warning names them.
_WARNED_LAYERS: Mapping[str, str] = {
    "project-toml": "The project's .vibe/config.toml",
    "agent-profile": "The active agent profile",
}


def ignored_user_config_only_warnings(
    layer_name: str, data: Mapping[str, Any]
) -> list[str]:
    """The notices for a user-written layer whose values the merge drops."""
    label = _WARNED_LAYERS.get(layer_name)
    if label is None:
        return []
    return [
        f"{label} sets {key}, which Vibe ignores there: only your user config"
        " (config.toml or config.d) or your organization's config can set it."
        for key in sorted(USER_CONFIG_ONLY_KEYS & data.keys())
    ]


def without_user_config_only_keys_elsewhere(
    layers: Sequence[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """``layers`` without the keys in any layer but those that may set them."""
    return [
        (
            name,
            data
            if name in USER_CONFIG_ONLY_LAYERS or USER_CONFIG_ONLY_KEYS.isdisjoint(data)
            else {
                key: value
                for key, value in data.items()
                if key not in USER_CONFIG_ONLY_KEYS
            },
        )
        for name, data in layers
    ]
