"""`/usage` opens the usage app: the plan's gauge, reset date and pay-as-you-go, then the agent statistics."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.usage._shared import handshake, stats_updated

handshake = handshake()
request_methods = {"account/read"}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    assistant_msg("Hi there."),
    stats_updated(),
    turn_completed(),
    "/usage\r",
    take_snapshot(),
]

screen_contains = (
    "Vibe plan  Pro",
    "42% used",
    "Resets on 1 Dec 2026 · Pay-as-you-go off: Vibe Code pauses at 100%",
    "Agent Statistics",
    "Steps                      3",
    "Session Prompt Tokens      12.3k (12,345), including 2k cached",
    "Session Completion Tokens  1.23k (1,234)",
    "Session Total LLM Tokens   13.6k (13,579)",
    "Last Turn Tokens           4.6k (4,600), including 1k cached",
    "Cost                       $0.0074",
    "Esc close",
)
