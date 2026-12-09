"""Two tall turns and a two-line draft that the page and edge key scenarios drive."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    paste,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

PAGE_UP = "\x1b[5~"
SHIFT_PAGE_DOWN = "\x1b[6;2~"
HOME = "\x1b[H"
END = "\x1b[F"
CTRL_END = "\x1b[1;5F"


def _turn(prompt: str, tag: str) -> Timeline:
    reply = "\n\n".join(f"{tag}{index:02d}" for index in range(1, 25))
    return [
        f"{prompt}\r",
        turn_started(),
        user_msg(prompt),
        assistant_msg(reply),
        turn_completed(),
    ]


TURNS: Timeline = [*_turn("hi", "a"), *_turn("more", "b")]

# PageUp and Home first move the caret; the second PageUp, the caret stuck, pages the conversation.
DRAFT_EDGE: Timeline = [*TURNS, paste("one\ntwo"), PAGE_UP, "X", HOME, "Y", PAGE_UP]
