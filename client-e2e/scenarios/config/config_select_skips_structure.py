"""A drag across /config selects its text only: the pane rules, the box border and the details pane stay unhighlighted and out of the copy, and the highlight follows the text a wheel notch scrolls."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

# "Active model" starts at column 32 of row 6; the drag ends on the bottom border, below the list.
_DRAG = "\x1b[<0;32;6M\x1b[<32;40;7M\x1b[<32;32;16M\x1b[<0;32;16m"
_WHEEL_DOWN = "\x1b[<65;50;8M"

expected_clipboard = (
    "Active model             mistral-medium-3.5\n"
    "Auto compact threshold   200000\n"
    "MCP servers              none\n"
    "Default agent            accept-edits\n"
    "Theme                    ansi-dark\n"
    "Copy on select           ● On\n"
    "Confirm before exit      ● On\n"
    "Voice dictation          ● On"
)

timeline: Timeline = [
    resize(16, 120),
    "/config\r",
    _DRAG,
    take_snapshot(),
    _WHEEL_DOWN,
    take_snapshot(),
]
