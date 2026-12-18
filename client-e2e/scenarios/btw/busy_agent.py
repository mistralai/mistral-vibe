"""A thread stays put and answers follow-ups while the main agent streams replies and tool output."""

from __future__ import annotations

from e2e.app_server.events import (
    AppServerEvent,
    assistant_delta,
    assistant_msg,
    bash_completed,
    bash_output_chunk,
    bash_started,
    complete_entry,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/sideQuestion": {"answer": "It is refactoring the parser."}}
request_methods = {"session/sideQuestion", "turn/interrupt"}


def _burst(round_: int) -> list[AppServerEvent]:
    reply, run = f"reply-{round_}", f"run-{round_}"
    events: list[AppServerEvent] = [
        assistant_msg("Working", entry_id=reply, generation_status="in_progress"),
        bash_started(f"make test-{round_}", run),
    ]
    for line in range(15):
        events.append(assistant_delta(reply, f" step {line}"))
        events.append(bash_output_chunk(run, f"line {line}\n"))
    events += [complete_entry(reply), bash_completed(run, f"make test-{round_}", "ok")]
    return events


_BURSTS = len(_burst(0)) * 2

timeline: Timeline = [
    {"resize": (31, 80)},
    "refactor the parser\r",
    turn_started(),
    user_msg("refactor the parser"),
    *_burst(0),
    *_burst(1),
    *_burst(2),
    *_burst(3),
    assistant_msg("All done: the parser is refactored."),
    turn_completed(),
    {"release": 2},
    "/btw what is it doing?\r",
    {"release": _BURSTS},
    take_snapshot("side_chat"),
    "and why?\r",
    {"release": _BURSTS},
    "\x1b[27u",
    {"release": 2},
    take_snapshot("after"),
]

screen_contains = (
    "⏵ btw · what is it doing? · 2 questions",
    "All done: the parser is refactored.",
)
screen_excludes = ("Esc back",)
