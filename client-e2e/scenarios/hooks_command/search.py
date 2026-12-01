"""/hooks filters by name, event, command or match, hiding files with no match."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import listed

handshake = {"hooks/list": listed()}
request_methods = METHODS

timeline: Timeline = ["/hooks\r", "/", "notif"]

# notify sets no match: the pane says what it runs for instead.
screen_contains = (
    "User · /home/user/.vibe/hooks.toml",
    "Match    none: runs for every notification",
    "Esc leave search",
)
screen_excludes = ("Project ·", "guard-kit")
