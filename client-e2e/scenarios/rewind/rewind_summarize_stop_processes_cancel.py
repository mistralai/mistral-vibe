"""Escape from a summary's stop-processes step goes back to its summarize option, instructions kept, without a notice or a new summary."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rewind._stop_processes import (
    SUMMARY_HANDSHAKE,
    SUMMARY_REFUSAL,
    SUMMARY_REFUSED,
)

timeline: Timeline = [*SUMMARY_REFUSED, "\x1b"]

handshake = SUMMARY_HANDSHAKE
request_methods = {"session/rewind/summarize"}

screen_contains = ("Summarize from here  keep the paths",)
screen_excludes = (SUMMARY_REFUSAL, "These background processes")
