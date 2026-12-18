"""A running call adds no row under its folded group, and unfolds into all its output from navigation mode."""

from __future__ import annotations

from e2e.app_server.events import (
    bash_completed,
    bash_output_chunk,
    bash_started,
    reasoning,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {
    "config/read": {"config": {"showThinkingNodes": True}},
    "runtime/read": {"runtime": {"config": {"showThinkingNodes": True}}},
}

_PROMPT = "build it"
_COMMAND = "make build"
_EFFECT_ID = "grouped-bash"
_CTRL_X = "\x18"
_RIGHT = "\x1b[C"
_DOWN = "\x1b[B"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    reasoning("I will run the build."),
    bash_started(_COMMAND, _EFFECT_ID),
    bash_output_chunk(_EFFECT_ID, "tick-1\n"),
    bash_output_chunk(_EFFECT_ID, "tick-2\n"),
    bash_completed(_EFFECT_ID, _COMMAND, stdout="tick-1\ntick-2\n"),
    # Turn start, queue drain, prompt, thought, call, two appends: the folded group shows its header alone.
    {"release": 7},
    take_snapshot("running"),
    # Ctrl+X lands on the folded group: → unfolds it, → enters it on the thought, ↓ reaches the running call.
    _CTRL_X,
    _RIGHT,
    _RIGHT,
    _DOWN,
    # Space unfolds the running call into everything it printed so far.
    " ",
    take_snapshot("expanded_running"),
    # The call settles and stays unfolded, now on its settled result.
    {"release": 1},
    take_snapshot("settled"),
]

screen_contains = ("Ran 1 command, thought", "tick-1", "tick-2")
