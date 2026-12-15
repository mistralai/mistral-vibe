"""A drag inside a link selects part of its text without opening it; the next click on the link, even outside the selected part, only clears the selection, and the one after opens it."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Action, Timeline, advance

env = {"SSH_TTY": "/dev/pts/0"}

_PROMPT = "give me a link to Google"
_URL = "https://www.google.com"
_ANSWER = f"Open [Google]({_URL}) in your browser."

# "Google" sits at columns 8-13 of row 11; the drag selects "Goog" and the click lands on the unselected "l".
_ROW = 11
_SELECT = f"\x1b[<0;8;{_ROW}M\x1b[<32;11;{_ROW}M\x1b[<0;11;{_ROW}m"
_CLICK = f"\x1b[<0;12;{_ROW}M\x1b[<0;12;{_ROW}m"

expected_actions = [Action("open_url", _URL)]

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _SELECT,
    _CLICK,
    # Past the double-click window: a quick second click would select the word instead.
    advance(600),
    _CLICK,
]
