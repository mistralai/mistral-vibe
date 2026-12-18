"""`/scratchpad` on a session whose agent saved no note says so and offers only refresh and close."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"session/scratchpad/read": {"files": [], "omittedFiles": 0}}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = ["/scratchpad\r"]

screen_contains = (
    "Scratchpad",
    "The agent has not saved any notes in this session.",
    "r refresh",
)
screen_excludes = ("Enter view", "open in editor")
