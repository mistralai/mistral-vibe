"""A lone running call hides its streamed output until Ctrl+X and Space unfold it, cleaned, and stays unfolded once settled."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash_completed,
    bash_output_chunk,
    bash_started,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "tail the log"
_EFFECT_ID = "streaming-bash"
_CTRL_X = "\x18"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    bash_started("tail -f app.log", _EFFECT_ID),
    bash_output_chunk(_EFFECT_ID, "downloading 42%"),
    bash_output_chunk(
        _EFFECT_ID,
        "old\r\x1b[31m... 99%\x1b[0m\x1b]0;hidden\x07\x00\x08\x7f\r\n\tfinishing",
    ),
    bash_output_chunk(_EFFECT_ID, "\x1b[2J\x1b[H\x07\x00\x08\x7f"),
    bash_completed(_EFFECT_ID, "tail -f app.log", stdout="done"),
    assistant_msg("Done."),
    turn_completed(),
    # Turn start, queue drain, prompt, call and two chunks: the folded call shows only its header.
    {"release": 6},
    take_snapshot("folded"),
    # Ctrl+X lands on the call, the newest item; Space unfolds everything it printed, cleaned of controls.
    _CTRL_X,
    " ",
    take_snapshot("unfolded"),
    # A controls-only chunk adds no visible row.
    {"release": 1},
    # The call settles and stays unfolded on its result.
    {"release": 3},
    take_snapshot("settled"),
]

screen_contains = ("Ran tail -f app.log", "done")
screen_excludes = ("finishing", "hidden")
