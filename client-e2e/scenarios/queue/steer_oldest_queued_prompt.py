"""Empty Enter steers only the oldest queued prompt; the next one stays queued."""

from __future__ import annotations

from e2e.app_server.events import (
    QUEUE_ITEM_ID,
    TURN_ID,
    assistant_msg,
    queued_turn,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_STEERED = user_msg("second")
_STEERED["params"]["entry"]["id"] = "queued-2"
_STEERED["params"]["entry"]["source"] = "turn_steer"

handshake = {
    "session/start": {"state": {"session": {"harness": "unified"}}},
    "session/turn/queue/steer": {
        "lastEventId": 5,
        "queueItemId": f"{QUEUE_ITEM_ID}-2",
        "turnId": TURN_ID,
    },
}
on_request = {"session/turn/queue/steer": [_STEERED]}

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_queue_updated([queued_turn(2, "second"), queued_turn(3, "third")]),
    {"release": 5},
    "\r",
    take_snapshot(),
]
