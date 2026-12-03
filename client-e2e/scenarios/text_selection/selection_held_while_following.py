"""A drag held at the bottom of a streaming transcript keeps its lines still: the copy is the line under the pointer."""

from __future__ import annotations

from e2e.app_server.events import assistant_delta, assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

_ASSISTANT_ID = "streaming-assistant"
_LINE = "The quick brown fox jumps over the lazy dog on line {:02d}."
_INITIAL = "\n\n".join(_LINE.format(i) for i in range(1, 31))
_STREAMED = "".join(f"\n\nA line streamed during the drag {i}." for i in range(1, 7))

# Press and drag along one row, before and after output streams in, while the transcript follows the newest output.
_PRESS = "\x1b[<0;12;20M"
_DRAG = "\x1b[<32;30;20M"
_DRAG_ON = "\x1b[<32;48;20M"
_RELEASE = "\x1b[<0;48;20m"

timeline: Timeline = [
    "tell me a story\r",
    turn_started(),
    user_msg("tell me a story"),
    assistant_msg(_INITIAL, entry_id=_ASSISTANT_ID, generation_status="in_progress"),
    assistant_delta(_ASSISTANT_ID, _STREAMED),
    {"release": 4},
    _PRESS + _DRAG,
    {"release": 1},
    _DRAG_ON + _RELEASE,
]

clipboard_contains = ("fox jumps over the lazy",)
clipboard_excludes = ("streamed", "\n")
