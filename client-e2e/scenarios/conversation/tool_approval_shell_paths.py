"""A shell approval groups image paths until p reveals them and collapses them again."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_IMAGES = [f"/tmp/images/photo-{n}.png" for n in range(1, 6)]
_ARCHIVE = "/tmp/archive"
_SENSITIVE = "/tmp/config/.env"
_COMMAND = (
    f"find /tmp/images/*.png {_ARCHIVE} -type f -name '*.png' -newer {_SENSITIVE}"
)
_ARGS = {"command": _COMMAND, "description": "Search for images"}
_REASON = "This command accesses files outside the workspace."
_PERMISSIONS = [
    *[
        {
            "scope": "outside_directory",
            "invocationPattern": path,
            "label": f"outside workdir ({path})",
        }
        for path in [*_IMAGES, _SENSITIVE]
    ],
    {
        "scope": "file_pattern",
        "invocationPattern": _SENSITIVE,
        "label": "accessing sensitive files",
    },
    {
        "scope": "outside_directory",
        "invocationPattern": _ARCHIVE,
        "pathScopeRoot": _ARCHIVE,
        "label": f"outside workdir ({_ARCHIVE})",
    },
]
_REQUEST = tool_approval(
    "bash",
    "shell",
    _ARGS,
    required_permissions=_PERMISSIONS,
    choices=["approve", "deny", "cancel_turn"],
    reason=_REASON,
)

timeline: Timeline = [
    "find recent images\r",
    turn_started(),
    user_msg("find recent images"),
    _REQUEST,
    take_snapshot("collapsed"),
    "p",
    take_snapshot("expanded"),
    "p",
]

screen_contains = (
    "Allow Vibe to run this command?",
    "Search for images",
    _COMMAND,
    _REASON,
    "Outside workspace: /tmp/images (5 image paths)",
    f"Outside workspace: {_SENSITIVE} (sensitive)",
    f"Outside workspace: {_ARCHIVE}",
    "1. Allow once",
    "2. Deny",
    "p show paths",
)
screen_excludes = (
    *_IMAGES,
    "outside workdir",
    "accessing sensitive files",
    "Always allow",
    "Allow for remainder",
)
