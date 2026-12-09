"""Hovering an unfocused empty `/hooks` field tints its row: a click there only focuses it."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, hook_file, listing
from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import hover

handshake = {
    "hooks/list": listing(hook_file("project", "/test/workdir/.vibe/hooks.toml", []))
}
request_methods = METHODS

timeline: Timeline = ["/hooks\r", "n", hover(40, 30), take_snapshot()]
