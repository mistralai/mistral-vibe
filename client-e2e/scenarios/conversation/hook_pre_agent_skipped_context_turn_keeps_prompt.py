"""A skipped turn no user prompt started leaves the prompt just sent on screen."""

from __future__ import annotations

from e2e.app_server.events import turn_completed
from e2e.app_server.scenario import Timeline

_PROMPT = "check the PR"
_CONTEXT_SKIPPED = turn_completed()
_CONTEXT_SKIPPED["params"]["turn"]["id"] = "turn-context"
_CONTEXT_SKIPPED["params"]["turn"]["queueItemId"] = None
_CONTEXT_SKIPPED["params"]["turn"]["skipReason"] = "Blocked the scheduled tick"

# The prompt shows before its echo; a context turn ends skipped in between.
# Request events skip the enqueue's queueItemId stamping, unlike timeline batches.
on_request = {"session/turn/enqueue": [_CONTEXT_SKIPPED]}

timeline: Timeline = [f"{_PROMPT}\r"]

screen_contains = (f"> {_PROMPT}",)
