"""Tab, Shift+Tab and a click switch `ask_user_question` tabs, drawn like the browser tabs."""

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

_TAB = "\t"
_SHIFT_TAB = "\x1b[Z"
_UP = "\x1b[A"
# Press and release on the Cache tab, in 1-based terminal coordinates.
_CLICK_CACHE = "\x1b[<0;33;30M\x1b[<0;33;30m"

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
    # Answering the first question opens the second.
    "\r",
    take_snapshot("answered_tab"),
    _CLICK_CACHE,
    # Shift+Tab wraps back past the first tab to the last one, Cache.
    _SHIFT_TAB,
    _SHIFT_TAB,
    _SHIFT_TAB,
    # Tab leaves the free-text row while it is being typed in and wraps to Database.
    _UP,
    "draft",
    _TAB,
    # Back on Cache, the draft is still there.
    _SHIFT_TAB,
]

# Ending on Cache with its draft needs the click, both wraps and the kept draft.
screen_contains = (
    "│  Database ✓    Framework    Cache ",
    "Which cache?",
    "3. draft",
    "Tab/←→ switch tab",
)
