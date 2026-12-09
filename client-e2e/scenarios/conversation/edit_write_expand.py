"""Edit and write results start folded and toggle open and closed on click."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    edit_file,
    turn_completed,
    turn_started,
    user_msg,
    write_file,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "edit then write"

_OLD = "alpha\nbeta\ngamma\n"
_NEW = "alpha\nBETA\ngamma\n"
_CONTENT = "def hi(name: str) -> str:\n    return name\n"


def _click(row: int) -> str:
    # Column 3: right of the open group's outline, which folds the group itself.
    return f"\x1b[<0;3;{row}M\x1b[<0;3;{row}m"


timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    edit_file("notes.txt", [(1, _OLD, _NEW)]),
    write_file("greet.py", _CONTENT),
    assistant_msg("Done."),
    turn_completed(),
    _click(11),
    _click(12),
    _click(17),
    _click(12),
    _click(13),
    take_snapshot(),
]
