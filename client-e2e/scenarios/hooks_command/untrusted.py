"""In a folder that is not trusted, the project's hooks file is named but not loaded, and new hooks go to the user file."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, USER, hook_file, listing
from e2e.app_server.scenario import Timeline

handshake = {
    "hooks/list": listing(
        hook_file("user", USER, []), untrusted="/srv/repo/.vibe/hooks.toml"
    )
}
request_methods = METHODS

timeline: Timeline = ["/hooks\r"]

screen_contains = (
    "Hooks · 0 configured",
    "No file yet: press n to add a hook here",
    "Not loaded: /srv/repo/.vibe/hooks.toml. This folder is not trusted",
    "n new",
)
