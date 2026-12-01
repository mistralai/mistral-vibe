"""A file whose hooks do not load highlights the line saying why, and Enter opens the file in the editor."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, hook_file, listing
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.hooks_command._data import NOTIFY

_BROKEN = {
    **hook_file("project", PROJECT, [], editable=False),
    "problem": "The file is not valid TOML: Expected '=' after a key (at line 3, column 6)",
}

handshake = {
    "hooks/list": listing(
        _BROKEN, hook_file("user", "/home/user/.vibe/hooks.toml", [NOTIFY])
    )
}
request_methods = METHODS
# The editor returns at once; the list then reads the files again.
env = {"VISUAL": "true"}

# Up from the first hook lands on the line saying why the project file does not load.
_UP = "\x1b[A"
timeline: Timeline = [
    "/hooks\r",
    _UP,
    take_snapshot("problem"),
    "\r",
    take_snapshot("reread"),
]

screen_contains = (
    "! The file is not valid TOML",
    "↑↓/jk navigate  Enter/o open file  n new",
)
