"""New directories have no grant root and must not be described as files."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_HOME = "/home/e2e-user"
env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "HOME": _HOME}
_PATHS = [
    f"{base}/{name}" for base in ("", _HOME, f"{_HOME}/projects") for name in "abcd"
]
_COMMAND = "mkdir -p /{a,b,c,d} ~/{a,b,c,d} ~/projects/{a,b,c,d}"

timeline: Timeline = [
    "create directories\r",
    turn_started(),
    user_msg("create directories"),
    tool_approval(
        "bash",
        "shell",
        {"command": _COMMAND},
        required_permissions=[
            {"scope": "outside_directory", "invocationPattern": path} for path in _PATHS
        ],
    ),
    {"release": 4},
    "p",
]
screen_contains = (
    _COMMAND,
    "Outside workspace: /a",
    "Outside workspace: ~/a",
    "Outside workspace: ~/projects (4 paths)",
    "~/projects/a",
)
