"""Hovering an `ask_user_question` tab or option tints it; the open tab keeps its bar."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

# SGR button 35 is pointer motion with no button held, in 1-based terminal coordinates.
_HOVER_FRAMEWORK_TAB = "\x1b[<35;20;30M"
_HOVER_OPEN_TAB = "\x1b[<35;6;30M"
_HOVER_NO = "\x1b[<35;10;35M"

_QUESTIONS = [
    {
        "header": header,
        "question": f"Which {header.lower()}?",
        "options": [{"label": "Yes"}, {"label": "No"}],
    }
    for header in ("Database", "Framework", "Cache")
]

timeline: Timeline = [
    "set up\r",
    turn_started(),
    user_msg("set up"),
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
    {"release": 5},
    _HOVER_FRAMEWORK_TAB,
    take_snapshot("tab"),
    _HOVER_OPEN_TAB,
    take_snapshot("open_tab"),
    _HOVER_NO,
    take_snapshot("option"),
]
