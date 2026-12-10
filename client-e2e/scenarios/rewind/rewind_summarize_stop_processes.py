"""A summary refused for running background processes offers to stop them; confirming re-sends it, instructions kept, stopping them."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rewind._stop_processes import SUMMARY_HANDSHAKE, SUMMARY_REFUSED

timeline: Timeline = [*SUMMARY_REFUSED, take_snapshot(), "\r"]

handshake = SUMMARY_HANDSHAKE
request_methods = {"session/rewind/summarize"}

screen_contains = ("⏵ Conversation summarized",)
screen_excludes = (
    "These background processes",
    "Rewind to:",
    "Summarizing conversation",
)
