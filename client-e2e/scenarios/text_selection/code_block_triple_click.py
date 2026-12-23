"""Triple-clicking a code row copies the whole block as written, indentation and blank lines included."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "    if ready:\n        start()\n\n    stop()"

_PROMPT = "show an indented block"
_ANSWER = f"```\n{expected_clipboard}\n```"
# On `start()`, the block's second row.
_CLICK = "\x1b[<0;14;13M\x1b[<0;14;13m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _CLICK * 3,
]
