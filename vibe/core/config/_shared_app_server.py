"""Only the organization's config, the user's own config or GrowthBook turns
on the shared app server.

``experimental_shared_app_server`` picks the process that serves every
interactive CLI of a Vibe home, so a value that follows one folder or one
session cannot hold it. The merge drops it from every other layer: a trusted
project's ``.vibe/config.toml``, an agent profile and a session's overrides.
GrowthBook (``vibe_cli_shared_app_server``, VIBE-6440) sits below the user's
config, so a user who sets the key keeps their value, and it only ever turns
the key on: once the rollout stops serving it, the next value the CLI caches
is off again.

``VIBE_EXPERIMENTAL_SHARED_APP_SERVER`` is dropped as well. The CLI reads it
itself, for one launch, before any app server runs. The value the app server
reports is the one the CLI caches for its next launches, so it must not keep
one launch's variable.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

SHARED_APP_SERVER_KEY: Final = "experimental_shared_app_server"
# The only layers whose value the merge keeps.
SHARED_APP_SERVER_LAYERS: frozenset[str] = frozenset({
    "default",
    "growthbook",
    "user-fragments-toml",
    "user-toml",
    "user-supplied",
    "managed-toml",
    "admin",
})
# Layers a person writes that may not set it, with how a warning names them.
_WARNED_LAYERS: Mapping[str, str] = {
    "project-toml": "The project's .vibe/config.toml",
    "agent-profile": "The active agent profile",
}


def ignored_shared_app_server_warning(
    layer_name: str, data: Mapping[str, Any]
) -> str | None:
    """The notice for a user-written layer whose value the merge drops."""
    label = _WARNED_LAYERS.get(layer_name)
    if label is None or SHARED_APP_SERVER_KEY not in data:
        return None
    return (
        f"{label} sets {SHARED_APP_SERVER_KEY}, which Vibe ignores there: only"
        " your user config (config.toml or config.d) or your organization's"
        " config can set it."
    )


def without_shared_app_server_outside_user_config(
    layers: Sequence[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """``layers`` without the key in any layer but those that may set it."""
    return [
        (
            name,
            data
            if name in SHARED_APP_SERVER_LAYERS or SHARED_APP_SERVER_KEY not in data
            else {
                key: value
                for key, value in data.items()
                if key != SHARED_APP_SERVER_KEY
            },
        )
        for name, data in layers
    ]
