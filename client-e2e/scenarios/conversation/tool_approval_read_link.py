"""Distinct read paths, permission warnings and an explicit line offset stay visible."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
_request = tool_approval(
    "read_file",
    "file_read",
    {"filePath": "config/link", "offset": 11, "limit": 3},
    reason="Check the deployment settings.",
    required_permissions=[{"label": "Sensitive file"}],
)
_request["params"]["callback"]["detail"].update(
    outsideDefaultScope=True, resolvedPath="/other/config.env"
)

timeline: Timeline = [
    "inspect settings\r",
    turn_started(),
    user_msg("inspect settings"),
    _request,
]
screen_contains = (
    "Resolved path: /other/config.env",
    "Requested path: config/link",
    "Read 3 lines of text starting at line 11",
    "Check the deployment settings.",
    "Sensitive file",
)
screen_excludes = ("Always allow", "Allow for remainder")
