"""A code preview opened over a working tip takes the wheel on the tip's rows and scrolls."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_PROMPT = "where is the entry point"
_ANSWER = "See [greet.py:12](code_preview/greet.py:12) for the entry point."

# The link label sits on one-based row 11; the tip two rows below it, under the popup.
_ROW, _COL = 11, 10
_HOVER = f"\x1b[<35;{_COL};{_ROW}M"
_WHEEL_ON_TIP_ROW = f"\x1b[<65;{_COL + 10};{_ROW + 2}M"

env = {"VIBE_REPLAY_USER_HINT": _TIP}

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER, generation_status="in_progress"),
    {"release": 4},
    advance(30000),
    take_snapshot("tip"),
    _HOVER,
    advance(300),
    take_snapshot("preview_over_tip"),
    _WHEEL_ON_TIP_ROW,
    take_snapshot("preview_scrolled"),
]
