"""The form wraps a long file path and takes a multi-line command; the hint under it wraps and keeps the box's height as focus moves."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, hook_file, listing
from e2e.app_server.scenario import Timeline, resize, take_snapshot

_DEEP = "/srv/monorepo/services/payments/backend/internal/tools/.vibe/hooks.toml"

handshake = {"hooks/list": listing(hook_file("project", _DEEP, []))}
request_methods = METHODS

_CTRL_J, _UP = "\n", "\x1b[A"
timeline: Timeline = [
    resize(40, 70),
    "/hooks\r",
    "n",
    "\t\t\t",
    "set -e",
    _CTRL_J,
    "make lint",
    take_snapshot("command"),
    _UP,
    _UP,
    take_snapshot("event"),
]

screen_contains = (
    "tools/.vibe/hooks.toml",
    "set -e",
    "make lint",
    "› A pattern is compared with the agent's name; main is the main",
)
