"""Esc before a prompt starts interrupts its turn however late the server starts it."""

from __future__ import annotations

from e2e.app_server.events import queued_turn, turn_started
from e2e.app_server.scenario import Timeline, advance

_started = turn_started()
_started["params"]["turn"]["queueItemId"] = queued_turn(1)["id"]

timeline: Timeline = ["first\r", "\x1b", advance(31_000), _started, {"release": 1}]
