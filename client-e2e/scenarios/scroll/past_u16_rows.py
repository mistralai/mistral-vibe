"""A transcript taller than 65,535 rows still shows its newest reply at the bottom and scrolls."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

_WHEEL_UP = "\x1b[<64;60;20M"


def _tall_reply(tag: str, lines: int) -> str:
    return "\n\n".join(f"{tag}{index:05d}" for index in range(1, lines + 1))


def _turn(prompt: str, reply: str) -> Timeline:
    return [
        f"{prompt}\r",
        turn_started(),
        user_msg(prompt),
        assistant_msg(reply),
        turn_completed(),
    ]


# Each tall reply takes about 24,000 rows: three of them pass the 65,535 rows a `u16` holds.
timeline: Timeline = [
    *_turn("one", _tall_reply("a", 12_000)),
    *_turn("two", _tall_reply("b", 12_000)),
    *_turn("three", _tall_reply("c", 12_000)),
    *_turn("last", "newest reply"),
    take_snapshot(),
    _WHEEL_UP * 3,
    take_snapshot(),
]

screen_contains = ("c11999",)
