"""A reply to a steer stays shown when a subagent's result wakes the model after it."""

from __future__ import annotations

from e2e.app_server.events import (
    agent_result,
    assistant_msg,
    model_wait_completed,
    model_wait_started,
    subagent,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

_STEER = user_msg("what does main do?", entry_id="steer-1")
_STEER["params"]["entry"]["source"] = "turn_steer"

# The model waits again after answering the steer; this second wait has settled.
_SECOND_WAIT = model_wait_started()
_SECOND_WAIT["params"]["entry"].update(
    id="effect-model-wait-2",
    generationStatus="completed",
    state={"status": "completed", "outputText": ""},
)

timeline: Timeline = [
    "map the repo\r",
    turn_started(),
    user_msg("map the repo"),
    subagent("map the modules"),
    model_wait_started(),
    model_wait_completed(),
    _STEER,
    assistant_msg("main starts the server."),
    _SECOND_WAIT,
    agent_result("completed", output="Modules: app, server, cli."),
    assistant_msg("The explorer mapped three modules."),
    turn_completed(),
]

screen_contains = (
    "main starts the server.",
    "The explorer mapped three modules.",
    "Worked for <1s · 1 tool call",
)
